# Automation Setup Guide — @theimpactstory

This repository runs a **₹0-infrastructure, end-to-end daily Instagram + Facebook pipeline** on GitHub Actions.

## What runs automatically

| Workflow | Schedule (IST) | What it does |
|---|---|---|
| **Daily Kit Builder** (`.github/workflows/daily_build.yml`) | Daily at **17:10 IST** (`11:40 UTC`) | Researches 2 fresh (<48h) India-positive stories via Gemini + Google Search, fetches real photos/footage via Pexels (30-day dedup, zero AI images), generates ElevenLabs `eleven_v4` voiceover (5-voice pool), renders `p1.png`, `reel.mp4`, `reel_cover.png`, `story.png`, writes `batch.json`, `publish.json`, `POST_GUIDE.md`, commits to `main`, and sends your review alert. |
| **Hourly Auto-Publisher** (`.github/workflows/hourly_publish.yml`) | Hourly **09:03–21:03 IST** (`03:33–15:33 UTC`) | Reads today's `posts/<date>/publish.json`, verifies the strict **page lock** (`@theimpactstory` IG `30356690913932651` / FB Page `1537359822783407`), verifies HTTP 200 on every media URL, publishes due `"planned"` items to Instagram & Facebook via the Meta Graph API, writes back `post_ids` + `permalinks`, commits, and notifies you. |
| **Hold or Resume Post** (`.github/workflows/hold_item.yml`) | Manual (`workflow_dispatch`) | One-tap override from the GitHub web or mobile app to flip `p1`, `reel`, `story`, or `all` between `"hold"` and `"planned"`. |

---

## Step 1: Add GitHub Repository Secrets

Go to **GitHub repo → Settings → Secrets and variables → Actions → New repository secret** and add:

### Required secrets

| Secret | Where to get it |
|---|---|
| `GEMINI_API_KEY` | [Google AI Studio](https://aistudio.google.com/apikey) — used for daily story discovery, 2-source verification, captions, and Reel scripts (`gemini-4-hydrogen`). |
| `PEXELS_API_KEY` | [Pexels API](https://www.pexels.com/api/) (free) — used for real Indian documentary photos and HD video clips (zero AI images). |
| `META_ACCESS_TOKEN` | Meta Business Portfolio **System User** non-expiring token (see Step 2 below). Used to publish to Instagram `@theimpactstory` and Facebook Page `The Impact Story`. |

### Strongly recommended / optional secrets

| Secret | Purpose |
|---|---|
| `ELEVENLABS_API_KEY` | Enables the 5-voice ElevenLabs `eleven_v4` Reel narration pool (if omitted, Reels automatically fall back to captions + procedural music bed). |
| `META_PAGE_ACCESS_TOKEN` | Optional — only needed if you use a separate Facebook Page token instead of a single System User token covering both IG & FB. |
| `TELEGRAM_BOT_TOKEN` & `TELEGRAM_CHAT_ID` | Optional — sends the 17:10 IST daily review alert (with direct `POST_GUIDE.md` link) and live publish confirmations straight to your Telegram. |
| `DISCORD_WEBHOOK_URL` | Optional — alternative or additional webhook notification channel. |

---

## Step 2: Create a Permanent Meta System User Token (No 60-Day Expiry)

1. Open [Meta Business Settings](https://business.facebook.com/settings) for the Business Portfolio owning **The Impact Story** (`1537359822783407`) and **@theimpactstory** (`30356690913932651`).
2. Go to **Users → System Users → Add** (Role: **Admin**), e.g. `impactstory-autopublisher`.
3. Click **Assign Assets** and assign:
   - Your **Meta App** (with Instagram Graph API & Facebook Login for Business enabled)
   - Facebook Page **The Impact Story** (`1537359822783407`) → Full Control / Manage Content
   - Instagram Account **@theimpactstory** (`30356690913932651`) → Full Control / Manage Content
4. Click **Generate Token**, select your Meta App, choose **Never expire**, and grant these permissions:
   - `instagram_basic`
   - `instagram_content_publish`
   - `pages_show_list`
   - `pages_read_engagement`
   - `pages_manage_posts`
5. Save the token as the GitHub Secret `META_ACCESS_TOKEN`.

> **Safety guarantee:** `automation/publish.py` hard-locks IG `30356690913932651` (`@theimpactstory`) and FB Page `1537359822783407` and verifies both IDs against Meta Graph API before every publish call. It will refuse to publish to any other account or page.

---

## Step 3: Safe Dry-Run Verification

1. **Test the Auto-Publisher safely (zero live posts):**
   - Go to **Actions → Hourly Auto-Publisher → Run workflow**
   - Set `date` to `2026-12-04` and check `dry_run = true`.
   - Confirm it validates `page_lock` and verifies HTTP 200 on `reel.mp4`, `reel_cover.png`, and `story.png`.
2. **Test the Daily Kit Builder:**
   - Go to **Actions → Daily Kit Builder → Run workflow** (leave `date` blank to build tomorrow's kit).
   - Open the newly committed `posts/<tomorrow>/POST_GUIDE.md` and inspect `p1.png`, `reel.mp4`, `reel_cover.png`, and `story.png`.
   - If you don't want it to auto-publish yet, immediately run **Actions → Hold or Resume Post** with `item = all`, `status = hold`.

---

## Local CLI Commands

```bash
pip install -r requirements.txt

# Build tomorrow's kit locally
python3 -m automation.build_daily_kit

# Dry-run today's publisher
python3 -m automation.publish --dry-run

# Hold a specific slot locally
python3 -m automation.hold --date 2026-12-24 --item p1 --status hold --reason "checking source"
```
