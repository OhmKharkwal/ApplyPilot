# 7-day cloud campaign (Claude Pro)

Runs as Claude Code **cloud routines** at 07:00, 13:00 and 20:00 IST, so it keeps running when your
PC is off. Each run:

| Step | Who | Tokens |
|---|---|---|
| pull encrypted state, discover (LinkedIn/Indeed/Naukri + Greenhouse/Lever/Ashby), dedupe, filter | script | 0 |
| score ≤20 pre-ranked jobs from a compact packet | routine session | ~10k |
| tailor top 5 (≥60% match) via the existing tailor prompt + validator; ATS PDF | session writes JSON, script validates/renders | ~12k |
| fill + submit public ATS forms (≤5/run, ≤15/day, window enforced) | script (headless Chromium) | 0 |
| answer queued questions from profile facts only | session | small |
| Telegram summary, push encrypted state | script | 0 |

## One-time setup
1. `applypilot campaign keygen`, then open `~/.applypilot/campaign_state.key` and copy its contents
   (don't paste it into chat).
2. Telegram: talk to @BotFather → `/newbot` → token. Send your bot any message, then open
   `https://api.telegram.org/bot<TOKEN>/getUpdates` to read your `chat.id`.
3. claude.ai/code → Environments → new environment for this repo:
   - Network access: **Full** (job boards, Telegram and the Playwright CDN aren't on the default allowlist).
   - Environment variables: `CAMPAIGN_STATE_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`.
   - Setup script: `bash campaign/cloud_setup.sh`.
4. `applypilot campaign push-state` (from your PC) uploads the encrypted profile/resume.
5. Create the routine (prompt: `Follow campaign/ROUTINE.md.`, model Sonnet, schedule
   `30 1,7,14 * * *` UTC = 07:00/13:00/20:00 IST).

## Going live
Set `campaign.start_date` and `campaign.live: true` in `campaign.yaml`, commit, push.
Until then every apply is a dry run (forms filled + screenshotted, never submitted).

## Pause / stop
- Pause: disable the routine at claude.ai/code/routines (state is kept).
- Stop submissions immediately: set `campaign.live: false` and push.
- After day 7 the scripts refuse to submit and the next run sends the final report;
  then delete or disable the routine.
- Local look at results: `applypilot campaign pull-state && applypilot campaign status`.
