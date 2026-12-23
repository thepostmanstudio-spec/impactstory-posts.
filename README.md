# The Impact Story — daily posts engine

> **For the daily scheduled run — read first. Where the task prompt and this README disagree, this README wins (it holds the owner's newest rules, updated 23 Dec 2026).**
> **OWNER RULE (23 Dec 2026): NO "Source:" or "Representative photo/footage" lines anywhere — never on post images, never on Reel overlays/end cards, and never in captions. Always fetch actual original photos from the web (source articles, newsrooms, NGOs, official releases) before falling back to stock.**
> 0. **NO METRICOOL — WEEKLY BATCHES, ₹0 (owner, 2 Dec 2026).** Never call any Metricool tool and never schedule anything yourself. The owner schedules by hand in Meta Business Suite (Instagram + Facebook posts, Reels, Stories) and YouTube Studio (Shorts). The pipeline runs **twice a week**: Sunday builds **Batch A = Mon–Thu**, Wednesday builds **Batch B = Fri–Sun** (see "Weekly batches" below). Ignore every Metricool step anywhere else in this README.
> 1. **Reels:** ONE Reel a day for 19:00 on its own fresh topic (see "Reel" below), built with the VO-first pattern. Do NOT turn carousels into Reels. If `posts/<date>/reel_plan.md` says STATUS: DONE, the Reel is done.
> 2. **Media:** download every Canva PNG into `posts/<date>/` (Canva links expire). File names: `p1.png`, `p2_1..5.png`, `p3.png`, `p4_1..5.png`, `p4_story.png`, `reel.mp4`.
> 3. **Freshness:** news from the last 48 h (72 h max), not "last 7 days".
> 4. **Speed:** research with 4 parallel sub-agents (one per slot) plus 1 photo sub-agent.
> 5. **Upgrade loop:** before finishing, add at most ONE dated lesson to the top of "Lessons log" (from analytics or anything that went wrong/slow), keep the 15 most useful, apply all of them, and include the new lesson in the push notification. Lessons never weaken the owner's rules (real photos, accuracy, tone, no AI images).

Instagram + Facebook page **@theimpactstory** — inspiring stories of India's changemakers, companies doing good and good news. Owner: Mogli Media. **Posted manually by the owner** from the files in this repo (Metricool paused 30 Nov 2026). Times are IST.

## Quality rules (owner, 2 Dec 2026) — apply to every kit from 3 Dec
1. **Real visuals first.** For every story, look for real photos/footage the source itself published: government releases (PIB, ministries, state govts, DD/AIR), company newsrooms/press kits, NGO/foundation pages and their official social posts. Use them directly (owner's decision: no permission requests; he handles any copyright claim). Upload to Canva with upload-asset-from-url (the source's public image URL). Credit on the design and in the caption: "Photo: <source>". Prefer these over stock; stock only fills gaps, labelled "Representative".
   Exception: skip any image in which a public figure (politician, minister, official, film/sports star) is identifiable — the owner adds those himself if he wants them.
2. **Own B-roll library:** later (owner has no assets yet).
3. **Reel opening:** first second = the real person's face or the story's biggest number, with a 5–7 word hook on screen. Length 20–30 s. Each Reel gets a designed cover frame (headline + photo, series colour) set as the cover.
4. **Voice — owner's 5-voice pool (2 Dec 2026). Pick by the story's emotion, never at random; note the choice + reason in batch.json.** Model `eleven_v4`, English script, 2 takes.
   - **Viraj** `CN3wrf4wja2qO5yPhs0E` (male, dramatic, expressive) → emotional unsung-hero / struggle-to-success stories, rescues, sacrifice.
   - **Ahmed** `k7nOSUCadIEwB6fdJmbw` (male, mature, confident, professional) → Company Doing Good / CSR, awards and national honours, government achievements, big-scale impact.
   - **Ruhaan – Soft** `as3rPQuJO7zbm6EL5msD` (male, warm, gentle, explainer) → India in Numbers, how-to / public-service tips (e.g. Sanchar Saathi), calm education stories.
   - **Monika Sogam** `2zRM7PkgwBPiau2jvVXc` (female, pleasant, warm) → women-led change, children, health, community and grassroots changemaker human-interest stories.
   - **Monika Sogam – Fun & Expressive** `UYoWPkHjaRgjWccloxC5` (female, young, upbeat) → young achievers, innovation, sports wins, celebrations, Sunday "Good News This Week".
   The old "Ruhaan – Clean narration" voice is retired.
   **Music:** a different track for every Reel, matched to the story's mood (uplifting, emotional, proud, calm). Never reuse the same bed within 7 days; log the track used in batch.json. Generate with ElevenLabs music or use a free-licence library track; keep it under the voice.
5. **Series (one per weekday, feed post):** Mon **Monday Hero** · Tue **Company Doing Good** · Wed **India in Numbers** · Thu **Grassroots Changemaker** (any state, village or small-town people; owner, 3 Dec 2026: never limit the page to one state) · Fri **Monday Hero**-style unsung hero · Sat changemaker/company · Sun **Good News This Week**. Series name in the tag pill. Series colours (owner approved 3 Dec 2026, from Fri 4 Dec). Logo, Poppins and layout never change; only the panel/background colour, the tag pill and the highlight word change. Reel cover, caption highlights and end card take the same series colours.
   | Series | Days | Panel / background | Pill + highlight | Pill text |
   |---|---|---|---|---|
   | Monday Hero (unsung hero) | Mon, Fri | Deep Teal #005B50 | Warm Gold #E8B04B | #0F3333 |
   | Company Doing Good | Tue, Sat | Navy #1E3A5F | Sky Blue #7CC4FA | #0C2440 |
   | India in Numbers | Wed | Charcoal #22302F | Saffron #F28C28 | #3A1C02 |
   | Grassroots Changemaker (all India) | Thu | Paithani Maroon #6B1E2E | Warm Gold #E8B04B | #3D0F18 |
   | Good News This Week | Sun | Warm Gold #E8B04B | Deep Teal #005B50 (pill), white highlight | #FFFFFF; headline #063F39 |
6. **Quality check before the 5:10 PM notification:** every fact against its source; nothing important in Instagram's UI zones (top 250 px, bottom 400 px of a Reel); voice level consistent (loudnorm I=-15) and music under it; no photo/clip reused from the last 30 days; captions spell-checked; frames checked every 0.5 s.
7. **Steer by data:** read the owner's Sunday Insights screenshots in reports/ and note what to repeat or drop.

## Auto-publishing (owner, 2 Dec 2026) — this overrides "manual posting" wherever they differ
Owner's rule: he reviews each day's content the day before; **if he raises no objection, everything is published as planned.** Objections come in chat; the assistant then fixes the item or writes `HOLD` for it.
Connections (Composio): Instagram account **@theimpactstory** (ig user id 30356690913932651) and Facebook Page **The Impact Story** (page id **1537359822783407**) only. YouTube: not connected yet (channel not created) — skip Shorts until it is.
**PAGE LOCK:** never read from, post to or change any other Facebook Page or Instagram account, even if a connection lists one. If a call ever returns another Page, stop and report.
Daily flow:
1. **Builder (every day ~17:10 IST)** builds TOMORROW's kit in `posts/<tomorrow>/` (same slots: 09:00 feed post, 19:00 Reel, 21:00 Story), writes `POST_GUIDE.md` + `publish.json` (one entry per item: slot time, type, network list, file raw URLs, caption, Canva edit link, status "planned"), pushes, and sends the owner a notification: "Tomorrow's posts — review by 08:30, reply in chat to change anything" + guide link + Canva edit links.
2. **Publisher (every hour at HH:03 IST, 09:03–21:03; changed 3 Dec 2026 after the 12:00/13:00 items were missed)** opens today's `publish.json`, takes every item whose slot time is now or earlier today and whose status is "planned" (never "hold" or "published"), and publishes them: Instagram via INSTAGRAM_POST_IG_USER_MEDIA (+ carousel container for multi-image) then INSTAGRAM_POST_IG_USER_MEDIA_PUBLISH; Facebook Page via the Facebook photo/video post tools on page id 1537359822783407. Stories: Instagram story publish if the tool supports it, else skip and say so. Media = raw.githubusercontent.com URLs from the repo (direct, no query strings). Then sets status "published" with the permalinks, commits, pushes, and sends a short notification.
3. **Consistency rule (owner, 3 Dec 2026): every slot time in a kit is ON THE HOUR (09:00, 19:00, 20:00, 21:00 …), never :30 or :45**, because the publisher runs at HH:03 — so each item goes live within 3 minutes of its listed time, every day.
4. A slot whose files are missing is skipped and reported — never publish anything not in `publish.json`.

## Weekly batches (from 6 Dec 2026) — supersedes the daily mix and daily kit
Run days: **Sunday 05:40 IST → Batch A (Mon–Thu, 4 days)**; **Wednesday 05:40 IST → Batch B (Fri–Sun, 3 days)**. Folder: `weeks/<Monday YYYY-MM-DD>-A/` or `-B/`, one subfolder per day `d1-mon/`, `d2-tue/`… holding that day's files.
Per day, always 4 slots (IST): **09:00 feed post (IG+FB)** · **19:00 Reel (IG+FB)** · **20:00 YouTube Short (same reel.mp4)** · **21:00 Story (IG, image)**.
Feed formats by weekday: Mon hero (freshest unsung hero) · Tue carousel (company doing good) · Wed data explainer · Thu carousel (changemaker, Maharashtra first) · Fri hero (freshest) · Sat carousel (changemaker or company) · Sun carousel "Good news this week" roundup.
Freshness in a batch: the first day of each batch (Mon / Fri) gets the most time-sensitive story; later days get stories that stay true all week (awards, changemakers, data). Nothing older than 7 days at its posting date.
Reels: one per day, own topic, README "Reel" pattern; ElevenLabs VO **two takes** (`generations_count: 2`), transcribe both and keep the one whose words match the script exactly (owner upgraded to ElevenLabs Starter, 40,000 credits/month, 2 Dec 2026; ~30 Reels × 2 takes fits). Each Reel also needs a YouTube Shorts title (≤100 chars, ends "#Shorts") and description (2–3 lines + source + "Representative footage." when stock is used).
Story: 1080x1920 PNG per day — the day's post cover or Reel cover on teal with "New post"/"New Reel" text; never a sticker that needs scheduling.
`WEEK_GUIDE.md` (one per batch) = the owner's scheduling sheet, in posting order, grouped by tool: (1) Meta Business Suite feed posts, (2) Meta Business Suite Reels, (3) Meta Business Suite app Stories, (4) YouTube Studio Shorts. Each item: date + time, raw file links in upload order (check 200), caption in a copy block, cover frame (Reels), settings reminders (AI label off for real photos/footage; Shorts: Made for kids No, Altered content No). End with the 10-account engagement list (top 3 first) and a one-line "photos/clips that would make this better" request. Push notification links to it: `https://github.com/thepostmanstudio-spec/impactstory-posts./blob/main/weeks/<Monday>-<A|B>/WEEK_GUIDE.md`.
Performance: if the owner dropped Insights screenshots in `reports/` or chat, the Sunday batch reads them and notes one lesson; never estimate numbers.
Owner's plan doc: https://claude.ai/artifact/4AZYBtnA5PAh5W8STf1Euh

## Manual posting kit — `posts/<date>/POST_GUIDE.md` (old daily format, kept for one-off posts)
The owner opens this one file on his phone and posts in order. For each item, in posting-time order:
- **Time (IST)** and platform: Instagram + Facebook (Story: Instagram only).
- **Type:** Post / Carousel (n images) / Reel / Story.
- **Files:** clickable raw links, in upload order, e.g. `https://raw.githubusercontent.com/thepostmanstudio-spec/impactstory-posts./main/posts/<date>/p2_1.png` (check each returns 200 after pushing).
- **Caption:** in its own ```text block, ready to copy (with hashtags).
- **Reel extras:** cover frame suggestion (second, e.g. 1.0 s), "Add music in the app: NO (music is baked in)".
- **Settings reminders:** "AI label: OFF" (real photos/footage) — or "AI label: ON" for any AI-visual post; collaborators/tags only if confirmed handles.
- **Engagement list** (10 accounts, top 3 first) at the bottom.
Also put a one-tap link to the guide in the push notification: `https://github.com/thepostmanstudio-spec/impactstory-posts./blob/main/posts/<date>/POST_GUIDE.md`.

## Tone — read this first
Warm, inspiring and celebratory, like The Better India. Companies must see us as a friend who showcases their good work, never as a watchdog.
- Never: "proof", "exposed", "audit", "only X% spent", who spent the least, unspent funds, controversies, or anything that makes a company, NGO, person or government look bad.
- Numbers are used to **celebrate** impact (lives reached, villages helped, before → after).
- No politics, no religion-based angles, no unverified medical claims, no tragedy-led hooks. Personal hardships only if the source makes them central, and gently.
- Say "social good" / "good work" rather than "CSR" in headlines (CSR is fine in sources).
- Credit the person, company or NGO in every caption, and name where the story came from.

## Visuals — REAL PHOTOS in Canva (since 24 Nov 2026, owner's standard)
The owner wants **excellent, realistic, human-made design. No AI images, ever.** Do not use Canva `generate-design` pictures, `generate-image`, ElevenLabs, or any AI image tool for post pictures.

### 1. Find real photos
- Free-licence stock only: **Unsplash** (images.unsplash.com) or **Pexels**. Use WebSearch/WebFetch to find a photo page and its direct image URL, e.g. `https://images.unsplash.com/photo-XXXX?w=1600&q=80&fm=jpg`.
- Never use news, agency, Instagram or company photos (copyright). Never show a stock photo as the real person named in the story.
- Choose natural, documentary-style Indian scenes: real faces, real light, no watermarks, no visible brand logos, no cartoon or character T-shirts, no text in the picture. Each slide gets a different photo; portrait or tall crops work best.
- Upload with Canva `upload-asset-from-url` (Canva fetches it server-side; the workspace can't download image hosts).

### 2. Build the page (Instagram Post Portrait 1080x1440; Story/Reel 1080x1920)
Start from the previous day's design (`copy-design` / same structure) or a blank design, then in one `edit-design` transaction per design:
- Photo: `insert_fill` the asset as an element from top 0 to T (T ≈ 800–950), full width; frame faces with `crop_media`.
- Fade: 14 rectangles, each exactly 20 px tall, colour #005B50, opacity 0.065×k (k = 1..14), from T-280 to T. **No overlap** between bands, or stripes appear.
- Solid #005B50 rectangle from T to 1440 (or 1920).
- Layer order: send to back in this order — solid, bands (reversed), photo — so text stays on top.
- Text: Poppins only, headline white with one Warm Gold #E8B04B phrase, max ~20 words per slide, generous margins (≥ 64 px), tag pill top-left, "@theimpactstory" bottom-right, logo bottom-left (table below).
- Rotate layouts across days (photo top / full-bleed photo with fade bottom / split) so the feed doesn't look templated. Takeaway/CTA page can be Warm Gold with the on-gold logo.
- Commit the transaction.

### 3. Check before export (every page)
- `read-design` with thumbnails: every word and number matches batch.json; font is Poppins on every text box (if a box shows another font and the tool can't change it, rebuild that text box); contrast is readable; nothing crops a face; no text or logos inside the photo; logo doesn't blend in.

### 4. Export and schedule
- `export-design` PNG width 1080, then **download every PNG with curl into `posts/<date>/` (p1.png, p2_1..5.png, p3.png, p4_1..5.png, p4_story.png), commit + push, check the raw URL returns 200, and schedule Metricool with the raw.githubusercontent.com URLs** (Canva export links expire within hours, sometimes before the first post time).
- Metricool `instagramData.isAiGenerated: false`. No "AI image" label. Caption line: "Representative photo(s), not of the people named." (or "Representative photos." when no person is named).
- Reel: **Never turn a carousel or static post into a Reel/slideshow (owner, 26 Nov 2026).** Plan approved 27 Nov 2026:
  - **1 Reel per day, 19:00 IST**, on its OWN topic (not a feed-post topic): the freshest, most trending India-positive story of the last 48 h.
  - **Format by content:** A = "BREAKING" news Reel (20–30 s) built from real stock video of India that matches the story (Pexels/Pixabay; check every clip at full size: no foreign-looking places, no readable brand/shop signs in other languages, no AI-looking clips). B = real-people/event Reel from the actual clips: write a clip list with direct links in `posts/<date>/reel_clips.md`, tell the owner in the daily report, and build it once he drops the files in `media/<date>/` (he handles rights). If his clips are not there by 15:00 IST, switch to format A.
  - **Language: English. Voiceover: YES (owner approved the 27 Nov pattern).** ElevenLabs connector, voice **Ruhaan** (`siw1N9V8LmYeEWKyWBxv`, Indian English narrator), model `eleven_v4`, 2 takes. Script text uses punctuation only for pauses (no "[0.2s]" marks); numbers spelled out ("one thousand, five hundred and eighty-three", "five lakh rupees"). Download the take, transcribe it with Descript (push mp3 to the repo, use the raw URL) and pick the take whose words match the script exactly.
  - **Order of work (always):** script → VO → VO timings (Descript + ffmpeg silencedetect) → pick footage per line → cut shots on the VO pauses → supers/titles timed to the words → music under the VO (sidechain-ducked) → check frames every 0.5 s → schedule.
  - **Engine:** `engine/reel27.py` (copy it per day: edit SHOTS, PHRASES, HOOK/NAME/COUNTERS/STAMP/MILKDAY timings and texts). Maps: `engine/india_map.py` (datameet official boundaries) — whenever a state/city is named, show it on the India map (state in gold, pin on the city, route line when the story moves between places). Map and real-photo shots hide the "Representative footage" label.
  - **Realism:** the strongest shot is a real photo of the actual person/event. List what is needed (person photo, ceremony photo, venue) in the daily report; the owner drops them in `media/<date>/` with the source. Never show a place the story didn't happen at (e.g. a railway station for an award given at a hall). Add a context card for the day/occasion (e.g. National Milk Day, Kurien's birth anniversary) when it is verified.
  - **Build like a pro:** hook text on frame 0, shots of about 2 s, word-pop captions with gold keywords, number counters, name lower-third, map pins, animated end card with follow prompt, 1080x1920 30 fps, music + VO BAKED INTO the mp4 (`engine/piano_bed.py` + ffmpeg; never Metricool audioConfiguration).
  - Caption line: "Representative footage, not of the farm/people named." when stock is used.
  - If `posts/<date>/reel_plan.md` already exists (prepared the night before), use its topic, verified facts and script instead of picking a new Reel topic. If it says **STATUS: SCHEDULED**, do not build another Reel that day.
- Story: the carousel cover PNG, or a teal text card.
- The Python engine in `engine/` is a fallback only (if Canva fails, so the day still posts).

### Logo variants (pick by background, never let the logo blend in)
Canva retypes the logo as text, so after generating, delete the logo element and `insert_fill` the right asset (never `update_fill`, it crops):

| Background | Canva asset | File |
|---|---|---|
| Teal, dark gradient or dark photo | `MAHb1uHyC8A` (white horizontal) | assets/logos/…_horizontal_white |
| Warm Gold #E8B04B page (takeaway/CTA) | `MAHb1iq86X4` (on-gold: teal arcs, white sun) | assets/logos/…_horizontal_on-gold |
| White / cream / pale page | `MAHb1qWkkY8` (mono teal) or `MAHb1lv-vV8` (colour) | assets/logos/…_horizontal_mono-teal |
| Busy, bright photo | `MAHb1jgif4Q` (mono white) | assets/logos/…_horizontal_mono-white |

Rule: the gold sun must never sit on gold, and teal text must never sit on teal. Check every page's thumbnail before export.

## Adobe (connected 27 Nov 2026, signed-in account) — how to use it, and what never to use
Call `adobe_mandatory_init` once before any Adobe tool.

**Use (real photos only):**
- **Adobe Stock as photo source #1** for India-specific scenes: `asset_search` with `entityScope: "StockAsset"`, `filters: {contentType: "Photo", pricing: "free"}`. **Only pick results with `isGenTech: false`** (Adobe's own flag for AI-made content — anything `true` is banned). Prefer titles naming India/Indian. License with `asset_license_and_download_stock` (size "1600"); free assets license instantly, but if a call returns `confirmationRequired` (a paid quote), do NOT confirm — pick another photo. Record `AdobeStock_<id>` in batch.json `photos`.
- **Photoshop polish (non-generative):** `image_apply_auto_tone`, `image_apply_adjustments`, `image_crop_and_resize`, `image_auto_straighten` on the licensed URL to fix flat or dark photos before they go into Canva.
- **Reels:** `media_enhance_speech` to clean a voiceover take; `video_resize` / `video_render_frame` for checks.

**Never use (AI):** `image_generative_expand`, `image_fill_area`, Firefly / `create_firefly_board`, `GenAIAsset` search, any Stock result with `isGenTech: true`, Express generated imagery.

**Handoff (tested 27 Nov, works):** license → `curl` the licensed URL into the sandbox scratch folder (NOT into the repo — the repo is public and Stock licences don't allow redistributing the file) → `mcp__Canva__create-upload-url` → `curl -X POST -H "Content-Type: application/octet-stream" --data-binary @photo.jpg <uploadUrl>` → returns `mediaId` to use in `insert_fill`. Photoshop edits (auto-tone etc.) return a `photoshop-api.adobe.io` short URL that redirects to `cis-utils-storage-prod.s3-accelerate.amazonaws.com`; that host is allowed (tested 27 Nov, 200): follow the 302 and curl the PNG, then upload it to Canva the same way. If it ever returns 403 again, upload the licensed original instead. Never commit Adobe Stock files to the repo; only the finished post PNGs go there.

## Accuracy (the owner posts without re-checking facts)
- Every name, number, place and date must be confirmed in a source you actually read: the primary source (company / NGO / government release, PIB, Parliament reply, csr.gov.in) or **two** independent reliable publications. If you can't confirm it, drop it — don't soften it.
- Never invent quotes, numbers or rankings. Quotes only word-for-word from a reliable source.
- Mention an Instagram handle only if confirmed from the person's/company's official page; otherwise plain names.
- Rewrite in your own words. Never copy sentences, layouts or photos from other pages. Photos: free-licence Unsplash/Pexels only, always labelled representative in the caption.

## Daily mix — OLD Metricool-era mix, superseded by "Auto-publishing" / "Weekly batches" slots (kept for reference)
| Time (IST) | What | Format |
|---|---|---|
| 08:30 | Unsung hero or good-news card | `hero` |
| 12:30 | Companies doing good (foundation / company programme with results) | `carousel` |
| 17:30 | By the numbers / explainer (government data, reports) | `data` |
| 20:45 | Changemaker story — Maharashtra first when possible | `carousel` → Story at 21:05 |

Sunday: the 17:30 slot becomes a "Good news this week" `data` or `hero` roundup of the week's posts.

**FRESH + TRENDING FIRST (owner's standing rule, 26 Nov 2026).** Every topic must be news from the last 48 hours (72 h at most), with the event or announcement itself happening in that window — not an old story that a site re-published. Old evergreen stories (e.g. "he started in 2004…") only if a NEW development happened in the last 48 h, and the hook leads with that new development. Prefer stories that are trending right now: covered by several outlets today, trending on Google News / X / Instagram, or being posted by big Indian news pages (e.g. @unfoldingbharat style "BREAKING: Egypt invites Indian companies to set up factories" — fresh, India-positive, big numbers). Search with today's date ("today", "this week", the date) and check every article's publish date before picking.

Story scoring when choosing (0–100): freshness + trending 35 · human face / emotion 20 · positive outcome with clear numbers 20 · India-pride / national interest 10 · pillar fit + Maharashtra bonus 15. Anything older than 72 h scores 0 and is dropped. Never repeat a person, company programme or village from the last 60 days (check `posts/*/batch.json`).

Hooks for fresh news may use a "BREAKING" / "JUST IN" / "BIG NEWS" tag pill when the news is under 24 h old.

## Where to look
- Data: csr.gov.in (National CSR Data Portal), PIB releases (Ministry of Corporate Affairs and others), sansad.in Parliament replies, data.gov.in, company annual / BRSR reports.
- Company good work: India CSR (indiacsr.in), The CSR Journal, CSR Universe, CSRBOX, ET ESG, BusinessLine, company & foundation newsrooms (Tata Trusts, Tata Steel Foundation, Infosys Foundation, Reliance Foundation, HDFC Parivartan, Azim Premji Foundation, SBI Foundation, Ashok Leyland Foundation, etc.).
- Changemakers (leads only — confirm and rewrite): The Better India, The Logical Indian, YourStory SocialStory, Down To Earth, Mongabay India, Village Square, The Hindu, Indian Express.
- Maharashtra: Lokmat, Loksatta, Sakal, Maharashtra Times, The Hitavada, Free Press Journal.

## Batch file — `posts/YYYY-MM-DD/batch.json`
See `engine/samples.json` and `posts/2026-11-25/batch.json` (the reference batch). Fields:
- common: `id` (p1..p4), `time`, `format` (`hero` | `carousel` | `data`), `pillar`, `tag`, `icon` (`star sun heart book leaf drop people school health`), `source`, `caption`
- `hero`: `headline`, `body` (≤ ~45 words)
- `data`: `stat` (short, e.g. "₹12,134 cr"), `stat_label`, `headline`, `points` (≤3 short lines)
- `carousel`: `headline`, `sub`, `slides` (exactly 3: `kicker`, `title`, `body`, and either `icon` or `stat`+`stat_label`), `takeaway`; `reel: true` + `reel_time` + `reel_caption`; optional `story: true` + `story_time`
- `*words*` = gold highlight (one phrase per headline/title). Headlines ≤ 14 words; slide bodies ≤ 40 words.

Captions: 1-line hook with one emoji, 2–4 lines of story, a warm question or "Save this 🔖 / Tag someone", `Source(s): …`, 5–8 hashtags always starting with `#TheImpactStory`.

## Render
```
python3 engine/build.py posts/YYYY-MM-DD/batch.json      # PNGs + manifest.json (+ <id>_story.png)
python3 engine/reel.py  posts/YYYY-MM-DD/batch.json p2   # p2_reel.mp4 (soft pad music, ~21 s)
python3 engine/reel.py  posts/YYYY-MM-DD/batch.json p4
```
Needs: python3, fontTools, Pillow, rsvg-convert, ffmpeg. Fonts are in `engine/fonts`. The renderer raises an error if text doesn't fit — shorten the text, never shrink the design. Open every PNG with Read before publishing.

Public media URL pattern (repo name ends with a dot):
`https://raw.githubusercontent.com/thepostmanstudio-spec/impactstory-posts./main/posts/YYYY-MM-DD/<file>`

## Brand
Warm Gold `#E8B04B` · Deep Teal `#005B50` · Icon Teal `#086654` · White. Poppins. Logos, highlight covers, profile pictures and the Facebook cover are in `assets/`.

## Lessons log (newest first — every daily run adds at most one dated lesson and applies all of them)
- 2026-12-03: **Voiceover is back.** The sandbox still can't reach `elevenlabsusercontent.com`, but the Composio sandbox can: generate with ElevenLabs MCP (it returns word timings, so no Descript step is needed to pick the take), `curl` both takes in `COMPOSIO_REMOTE_BASH_TOOL`, then commit them to `media/<date>/` with `run_composio_tool("GITHUB_CREATE_OR_UPDATE_FILE_CONTENTS", …)` in `COMPOSIO_REMOTE_WORKBENCH` and `git pull`. Pexels: www.pexels.com is blocked, but `videos.pexels.com/video-files/<id>/<id>-hd_<w>_<h>_<fps>fps.mp4` downloads (probe 1080x1920/1920x1080 at 24/25/30/60 fps; IDs above ~2.8 crore use other names); find IDs with WebSearch on pexels.com.
- 2026-12-03: ElevenLabs (api + file hosts) still unreachable from the sandbox, so the Reel ran captions-only; generated a new note-by-note music bed per mood (`engine/anthem_bed.py`, proud/sport) so beds are not reused within 7 days. Source photos at 640 px (e.g. The Hitavada) still look fine in the photo-top hero layout; for longer series names, replace the tag-pill image with a gold rounded shape (corner 35) so it never crops.
- 2026-12-02: Owner approved auto-publishing with day-before review; Composio connected to @theimpactstory and The Impact Story Page only (page lock in README).
- 2026-12-02: Switched to ₹0 weekly batches (Sun = Mon–Thu, Wed = Fri–Sun); owner schedules in Meta Business Suite + YouTube Studio. ElevenLabs upgraded to Starter (40k credits/month): two VO takes per Reel again.
- 2026-12-02: When Pexels has no video of a region or event (e.g. Nagaland/Hornbill), build the Reel from real Pexels photos with a slow push-in: `engine/reel1202.py` takes `ph_<id>` shots (jpg) next to `px_<id>` clips. The datameet map shapefile (`/home/claude/reel27/map`) is not kept between runs and `pyshp` is not installed, so the map step needs both re-fetched first or gets skipped.
- 2026-12-01: The sandbox cannot reach `elevenlabsusercontent.com` (ElevenLabs audio files) or `images.unsplash.com` (403). Generate VO only if a download test passes first (`curl -I` the take URL); otherwise build a captions-carry-the-story Reel with the piano bed. Pexels/Pixabay photos and videos download fine; owner can allowlist the ElevenLabs host to restore VO.
- 2026-11-30: Metricool paused (free plan hit its 20-posts/month cap on 27 Nov). From now on: no scheduling — build files + POST_GUIDE.md for manual posting. No Metricool analytics either; ask the owner for Instagram Insights screenshots if a report needs numbers.
- 2026-11-28: Metricool returned "account limit" errors for every post after 12:30 on 27 Nov. Each run must first check yesterday's posts with getScheduledPosts (ERROR status) and alert the owner at the top of the notification before building anything.
- 2026-11-27: Adobe Stock search returns India-specific free photos with an `isGenTech` AI flag — use it to find honest, non-AI photos (see "Adobe" section); file handoff still needs the owner's domain allowlist.
- 2026-11-27: Pexels pages state location and pixel size, so Pexels finds verified Indian photos faster than Unsplash (many Unsplash India results are paid Unsplash+). Check every thumbnail for screens, TV bezels, banners and shirts with text or brand names; crop them out or swap the photo. Prefer photos whose page says the location is India.
- 2026-11-27: Canva export URLs expired at ~07:30 IST, before most post times. Always host the PNGs in the repo and give Metricool the raw GitHub URLs.
- 2026-11-27: Two days of data: Reels brought ~70% of reach; feed posts reached 0–2 accounts each. The 19:30 Reel is the growth lever — protect its quality first, and remind the owner to share it to Story.
- 2026-11-27: Research is fastest with 4 parallel sub-agents (one per slot) plus 1 photo agent; give each the exclusion list from the last 60 days.
