# Auto Approve Join Request Bot

## New features
- 🖼 **Per-channel welcome media** (photo / video / GIF / document) — Channel → Welcome → Add Photo/Video/GIF
- 📊 **Stats dashboard** — Owner Panel → Stats Dashboard (approvals, DMs, follow-ups, 7-day trend, server health)
- 📣 **Safe broadcast** — preview + confirm, live progress, Stop button, FloodWait handling, dead-user cleanup (`/broadcast` or Owner Panel)
- 🌐 **Web server / webhook mode** — `/health` endpoint for Railway, optional `/webhook/<secret>` for join requests
- 📨 **Multi-channel posting** — `/send -100111 -100222 -100333` or `/send all`
- ⏰ **Follow-up message after 3 days** — text & buttons set by owner (Owner Panel → Follow-up Msg)
- 👋 **Bye message** — set by owner (Owner Panel → Bye Message)
- 🧪 **Unit tests + logging** — `python -m unittest discover -s tests -v`, `LOG_LEVEL` / `LOG_FILE`

## Owner tools (latest)
- 🔔 **New channel alert** — when someone adds the bot to a channel/group, every owner gets `user + channel link + member count` with **🚫 Ban User / 🚪 Leave Channel / 🚫 Ban + Leave** buttons (not sent when an owner adds it).
- 🚫 **Ban system** — `/ban <id>`, `/unban <id>`, `/banned`. Banned users are ignored by the bot, removed from broadcasts, and the bot leaves instantly if they add it again. Ban checks run from RAM (no DB hit).
- 🚪 `/leave <channel_id>` — bot leaves that channel and forgets it.
- ✅ **Approve all channels** — Owner Panel → *Approve All Channels* or `/approveall` (one channel after another, live progress + Stop).
- 🧹 **Inactive users cleanup** — Owner Panel → *Clean Inactive Users* or `/cleanup`. Removes users who blocked the bot / deleted their account (silent check, unverifiable users are kept).
- 💾 Broadcast auto-delete is now **OFF by default** (`BROADCAST_AUTO_DELETE_HOURS=0`), so nothing is held in RAM. Set it to e.g. `8` only if you really want it.


## 🤖🤖 Two bots, ONE Railway service (multi-bot mode)
Run `BOT_TOKEN_1` and `BOT_TOKEN_2` from the same code, in **one Python process / one Railway service** (shared RAM, one bill line).
No variable `BOT_TOKEN_<n>` set → the original **single-bot mode** (`BOT_TOKEN`) runs exactly as before.

**Deploy (Railway)**
1. Keep ONE service (this repo). Delete the second service (and any 2nd MongoDB service) once the new one works.
2. Service → *Variables* → add everything from `.env.example` → *Option A*: `API_ID`, `API_HASH`, `DATABASE_URL`, `BOT_TOKEN_1`, `OWNER_ID_1`, `BOT_TOKEN_2`, `OWNER_ID_2`.
3. Start command stays `python3 -m bot` (Procfile / railway.json / Dockerfile unchanged). *Settings → Networking → Generate Domain* if you want `/health`.
4. Deploy. In the logs you should see `Multi-bot mode: bot1, bot2` and `Bot 1 is running as @…`, `Bot 2 is running as @…`.
5. Open `https://<your-domain>/health` → `{"status":"ok","bots":[…]}`; `degraded` = one bot is down, `down` (HTTP 503) = all bots failed.

**What is separate per bot:** token, owner(s), Pyrogram session file (`Acceptor_1`, `Acceptor_2`), MongoDB database (`approve` / `approve_2`), userbot session, caches, locks, drafts, broadcast / approve-all jobs, force-sub, log channel, webhook secret.
**What is shared:** the Python process, the web server, API_ID/API_HASH, the MongoDB *server*.

**Safety rules (the bot refuses to start if broken):** two bots may not share a token, a (DATABASE_URL + DB_NAME) pair, a `USER_SESSION` or a `WEBHOOK_SECRET`.
`USER_SESSION` / `WEBHOOK_SECRET` / `BOT_TOKEN` are *never* inherited from the un-suffixed variable.

**Failure handling:** a bot with a wrong token is marked `failed` and the other keeps running; a crashed or disconnected bot is restarted on its own with back-off (5s → 5min). The process exits (so Railway restarts it) only when *every* bot has failed.

**Moving from two old services:** bot 1 keeps database `approve`. If bot 2 used its OWN MongoDB, set `DATABASE_URL_2=<its url>` and `DB_NAME_2=approve` (its data stays). If both used the SAME database before, their data is already mixed — back it up, then decide what to keep before starting.

## Deploy on Railway
1. Push this repo to GitHub, create a Railway project from it.
2. Add the variables from `.env.example` (at least `API_ID`, `API_HASH`, `BOT_TOKEN`, `DATABASE_URL`, `OWNER_ID`).
3. Start command is `python3 -m bot` (see `railway.json`). GitHub Actions runs the tests on every push.

> ⚠️ Never commit real secrets. Keep `API_HASH`, `BOT_TOKEN`, `DATABASE_URL` only in Railway variables.
