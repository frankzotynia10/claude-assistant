# Claude Assistant

A personal assistant you host yourself. It watches your email, calendars, Teams, pull requests and Asana,
shows only what needs you, and pushes the urgent ones to your phone. You can ask it about your day,
have it remember things, and set reminders in plain English.

It runs as one small Docker container, uses your existing Claude subscription, and installs on an
iPhone as a home-screen app.

<p align="center">
  <img src="docs/inbox.jpg" width="250" alt="Inbox: reminders first, then items grouped by what needs you">
  <img src="docs/ask.jpg" width="250" alt="Ask: questions and reminders in a chat">
  <img src="docs/memory.jpg" width="250" alt="Memory: reminders, facts and items marked not important">
  <img src="docs/connectors.jpg" width="250" alt="Connectors: switches for each source, and adding new ones">
</p>
<p align="center"><sub>Sample data</sub></p>

**Contents:** [What it does](#what-it-does) · [How it stays cheap](#how-it-stays-cheap) ·
[Safety](#safety) · [Setup](#setup) · [Configuration](#configuration) · [API](#api) ·
[Development](#development)

## What it does

### Inbox

Your [reminders](#ask-and-memory) first, then everything that needs you, sorted into **Needs you** and
**Worth a look**. The **Everything** view adds low-priority items. New "Needs you" items are pushed to your
phone.

- Tap an item to expand it, tick the box when it's done, or swipe left to dismiss it.
- Swipe right if it's **not important**.
- Pull down to check sources right away. [Relayed](#relaying-outlook-and-teams) Outlook and Teams data
  only updates when the next delivery arrives.

| Source | What shows up |
|---|---|
| **Gmail, Outlook mail** | Mail that needs a reply or action. Newsletters, sign-in alerts, codes and receipts are filtered out. |
| **Google Calendar, Outlook calendar** | Upcoming events, clashes across all calendars (the same event on two calendars doesn't count), and invites waiting for a reply. Can be limited to the meetings you care about. |
| **Teams** | Chats waiting on you: direct messages, mentions, and group questions aimed at you. One item per chat, and it clears itself once you reply. |
| **GitHub** | Open pull requests that involve you, with failing checks and review requests first. |
| **Asana** | Factory acceptance tests due this week: project, day and who runs each one. |

**It learns what you ignore.** Swipe an item right, or open it and tap **Not important**:

- **Emails and Teams chats** become examples for the sorter, which then hides similar ones. Automated
  email senders marked twice are skipped automatically. People never are.
- **Anything else,** such as a meeting or a pull request, stays hidden along with any others from the same
  source with the same title.

To undo one, find it under **Ask → Memory** and tap **Put back**.

**Pull requests** can be merged from the app. It re-checks first and refuses drafts, conflicts, and
checks that are failing or still running. If checks are failing, **Suggest fix** asks Claude to explain
why and propose a patch.

### Connectors

**Status → Connectors** shows where your items come from and whether each one is working. You can:

- Switch a connector on or off. Switching it off hides its items until you switch it back on.
- Change its settings, such as which repositories or calendars to read.
- Paste or replace a GitHub or Asana token.
- Test any connector the app checks itself. Relayed ones and private addresses have no Test button,
  because their items are sent to the app.
- Add up to 20 of your own, with no code:

| Type | What it's for |
|---|---|
| **Calendar link** | Any calendar with an iCal (`.ics`) link, such as a school, a team or a shared family calendar. Its events count when looking for clashes, unless you turn that off. |
| **News feed** | An RSS or Atom link. Shows entries from the last 3 days, up to 10, and only those with your keywords if you set any. |
| **Private address** | A secret web address that Home Assistant, n8n or a script can [send items to](#private-addresses). |
| **Siri shortcut** | A secret web address for [setting reminders and asking questions](#siri) by voice. |

Changes to a connector that's on are tested first and only saved if they work. No restart is needed.
If one stops working, the **Status** tab says so.

Two things can't be done from this page: signing in to Google or Microsoft, which is part of
[Setup](#setup), and adding a service with its own sign-in, like Slack, which needs a new file in
`app/sources/`.

### Ask and Memory

Chat about your day, with follow-up questions:

> **Which emails need a reply?** … **And which of those is most urgent?**
>
> **Remember that Dana is my manager**
>
> **Remind me every weekday at 8:30 to check the test list** … **Actually make it 9**

- **Facts** you ask it to remember are used in every answer and when sorting mail.
- **Reminders** go to the top of your Inbox as soon as you set them and stay there until you tick them.
  Give a time and you also get a push then. With no time, or only a day, there's no alert.
- **Repeating reminders** can be daily, weekdays or weekly, and need a time. Ticking one moves it to its
  next time; remove it for good under Memory.
- **Schedule questions** cover today and tomorrow, including meetings you keep out of the Inbox, except titles
  in `rules.ignore_event_titles` and ones you declined.
- The **Memory** page lists your reminders, facts and what you marked not important, with a button to
  remove or put back each one.

### Siri

Add a **Siri shortcut** under **Status → Connectors**. It gives you a secret address and the steps for
one iPhone shortcut. Then talk to it, and it works out whether you want a reminder or an answer:

> **Hey Siri, My Assistant** … *Yes?* … **Call Dana tomorrow at 3** … **Actually make it 4**
>
> **Hey Siri, My Assistant** … *Yes?* … **Stretch every weekday** … *What time?* … **10**

It remembers what you said for 10 minutes. By voice you can ask questions, add reminders, and change or
cancel ones you just added; anything else needs the app. If Claude can't be reached, a reminder still
goes on your list, without an alert. The shortcut also works from the Action button or Back Tap.

If your address is behind Cloudflare Access, it needs
[one more step](#7-phone-app-and-push-notifications).

### Reports

A place for scheduled jobs to deliver longer write-ups. Anything that can make an HTTP request can
post one (see [API](#api)), and your phone gets a push. Pull requests named in a report get a merge
button below it. Reports are markdown: headings, lists, bold, links and `| tables |` (on a phone each row
becomes its own block, with the first column as its title).

### Auction house report (optional, for fun)

A twice-daily World of Warcraft: Forever report posted to Discord: which herbs and fish are worth
gathering, which of your own goods are selling high, and small crafts that still profit at a
cautious price. It never suggests buying things to resell. `wow.max_craft_gold` (default 5) caps the
materials for any one recipe. Prices come from [Umbral Market](https://umbralmarket.com/forever).

## How it stays cheap

Plain code does all the watching. Claude only sees what the rules can't settle.

| Work | Who does it | Claude use |
|---|---|---|
| Checking sources every 20 minutes | Python and each service's API | none |
| VIPs, newsletters, calendar clashes, failing checks, reminders | Rules | none |
| Emails and Teams chats the rules can't judge | Haiku, up to 25 per call, once each | small |
| Ask and Siri | Haiku | when you ask |
| PR fix suggestions | Sonnet | when you tap |
| Morning brief (off by default) | Sonnet | one call a day |

A daily cap (`daily_call_limit`) stops all Claude calls once reached, and the **Status** tab shows
calls and tokens used.

## Safety

- **Claude can't act on its own.** Every call runs with no tools and no outside connections: text in,
  text out.
- **Mail, calendars and Teams are read-only.** The app never sends, replies, or changes events. Your Teams
  notes to yourself are never stored.
- **Only your own words can save a fact or set a reminder.** An email that says "remember this" is
  ignored, and the app writes each confirmation itself after the change is made.
- **Merging is always your tap,** with a confirmation first.
- **Your data stays on your server,** in one SQLite file. Claude is sent the text it needs to sort
  mail and chats, answer a question or suggest a fix. If you relay Outlook or Teams, that data also
  passes through whatever you use to relay it.
- **Saved tokens and private links stay on the server.** The Connectors page can replace them but never
  shows them again.
- **Every API call needs your token,** except a private address you made, which can only add
  or update its own items, and a Siri address, which can only add reminders and answer questions. The app can also require
  [Cloudflare Access](#7-phone-app-and-push-notifications) for anything arriving from the internet.

## Setup

These steps use Unraid paths. Any Docker host works with different folders.

### 1. Start the container

GitHub Actions tests and builds the image on every push to `main` and publishes it to
`ghcr.io/frankzotynia10/claude-assistant`. Nothing is built on the server.

```sh
mkdir -p /mnt/user/appdata/claude-assistant /mnt/user/appdata/claude-assistant-deploy
cd /mnt/user/appdata/claude-assistant-deploy
# copy docker-compose.yml, config.example.yaml and scripts/set_env.sh here, then:
cp config.example.yaml /mnt/user/appdata/claude-assistant/config.yaml   # edit this
bash set_env.sh                                                          # asks for secrets, writes .env
chown -R 99:100 /mnt/user/appdata/claude-assistant
docker compose pull && docker compose up -d
```

To update later, run the last line again. An open phone app reloads itself the next time you switch to it.

### 2. Claude

On a computer where you're signed in to Claude Code, run `claude setup-token` and save the result as
`CLAUDE_CODE_OAUTH_TOKEN`. Calls count against your plan's limits, so start with a modest
`daily_call_limit`.

### 3. Google (Gmail and Calendar)

1. In the [Google Cloud Console](https://console.cloud.google.com/), create a project and enable the
   **Gmail API** and **Google Calendar API**.
2. Under **OAuth consent screen**, choose External, add yourself as a test user, then **Publish app**.
   In Testing, Google expires the sign-in every 7 days. You'll see an "unverified app" warning when
   you sign in, which is expected for your own app.
3. Go to **Credentials → Create credentials → OAuth client ID → Desktop app** and download the JSON.
4. On your computer, in a copy of this repo: `pip install google-auth-oauthlib`, then
   `python -m scripts.auth_google path\to\client_secret.json`.
5. Copy the `data\google_token.json` it creates into `/mnt/user/appdata/claude-assistant/`.

### 4. Microsoft (Outlook and Teams)

1. In the [Entra admin center](https://entra.microsoft.com/), go to **App registrations → New
   registration** and allow any organizational directory and personal Microsoft accounts.
2. Under **Authentication**, turn on **Allow public client flows**.
3. Under **API permissions**, add the Microsoft Graph delegated permissions `Mail.Read` and
   `Calendars.Read`.
4. Save the Application (client) ID as `MS_CLIENT_ID`, restart, then run
   `docker exec -it claude-assistant python -m scripts.auth_microsoft` and follow the link.

This covers Outlook only. For Teams, or if your workplace blocks app registrations, use the relay below.

#### Relaying Outlook and Teams

Something that can already read your mailbox and chats sends them to the app. A scheduled Claude task
with the Microsoft 365 connector works. Check that your workplace allows it.

1. If you skipped the app registration, set `enabled: false` for `outlook_mail` and `outlook_calendar`.
   Leave `relay` on.
2. Schedule the task to collect recent mail, upcoming events and Teams messages. Data is only as fresh
   as its last run, so an hourly task can be an hour behind. If it pauses overnight, have the first run
   of the day look back over the whole gap.
3. Have it deliver to `/api/relay/outlook`. A cloud task can't reach a home server directly, so pass the
   data through something on your network that can, such as an n8n webhook.

```json
{
  "emails": [{"id": "m1", "subject": "Contract renewal", "sender": "dana@example.com",
              "senderName": "Dana Ruiz", "receivedDateTime": "2026-03-02T14:05:00Z",
              "summary": "Can you sign by Friday?"}],
  "events": [{"id": "e1", "subject": "Site visit",
              "start": {"dateTime": "2026-03-03T15:00:00", "timeZone": "UTC"},
              "end": {"dateTime": "2026-03-03T16:00:00", "timeZone": "UTC"}}],
  "events_complete": true,
  "messages": [{"id": "1772460300000", "chatId": "19:abc@thread.v2",
                "createdDateTime": "2026-03-02T14:05:00Z", "summary": "Are you free at 3?",
                "from": {"displayName": "Sam Lee", "email": "sam@example.com"}}],
  "chats": [{"id": "19:abc@thread.v2", "chatType": "group", "topic": "Install crew"}],
  "me": {"emails": ["alex@example.com"], "names": ["Alex Kim", "Alex"]}
}
```

- Every part is optional. [`app/sources/relay.py`](app/sources/relay.py) lists all the fields.
- Set `events_complete` only when `events` holds every upcoming event. Any that are missing are then
  treated as canceled.
- Teams messages are ignored without `me`, which is how the app knows your replies and mentions of you.
  Include your own messages, so a chat clears once you've answered it.
- Sending the same message twice is fine. Teams search can miss messages, so it helps to look back
  further than the last run, or to read busy chats directly.
- Your notes to yourself are dropped on arrival, but it's better not to send them at all.
- Meeting transcripts aren't supported.

### 5. GitHub

Create a [fine-grained token](https://github.com/settings/personal-access-tokens) with read access to
Pull requests, Commit statuses, Actions, Contents and Metadata. Paste it under **Status → Connectors →
GitHub**, or save it as `GITHUB_TOKEN`. To use the Merge button, give it write access to Pull requests
and Contents.

### 6. Asana and Discord (optional)

- **Asana:** My Settings → Apps → Developer apps → personal access token. Paste it under
  **Status → Connectors → Asana** and switch it on, or save it as `ASANA_TOKEN` and set
  `sources.asana.enabled: true`.
- **Discord:** channel settings → Integrations → Webhooks → New Webhook. Set `wow.enabled: true`,
  then paste the URL under **Status → Connectors → Auction house report**, or save it as
  `DISCORD_WEBHOOK_URL`. A private channel keeps the reports to yourself. If Discord can't be reached,
  the report goes to the Reports tab.

### 7. Phone app and push notifications

This needs iOS 16.4 or later and an **HTTPS** address.

1. Put the app behind a reverse proxy with a real certificate, for example
   `assistant.example.com` → `http://<server>:8787`.
2. Set `notify.public_url` to that address.
3. On the iPhone, open it in Safari and choose **Share → Add to Home Screen**.
4. Open **Assistant** from the Home Screen, enter your `API_TOKEN`, then turn on **Notifications** in
   the **Status** tab.

**Recommended: Cloudflare Access.** Proxy the address through Cloudflare, add an Access app that allows
only your email, and set SSL to *Full (strict)*. Then fill in `cloudflare_access` so the app rejects
proxied requests that skipped Cloudflare.

**For Siri,** add a second Access application for the same hostname with the path
`api/siri/*` and a **Bypass** policy that includes Everyone, because a shortcut can't sign in. The app
still turns away anything on that path without the secret key, and everything else stays behind your
sign-in.

## Configuration

Settings live in `/data/config.yaml`. [`config.example.yaml`](config.example.yaml) lists the ones
you're likely to change, with comments. Restart the container after editing it.

Changes made on the Connectors page are kept in `/data/connectors.json` and win over `config.yaml` and
`.env`. That file holds tokens and private links, so back it up with care and don't share it.

| Setting | What it does |
|---|---|
| `about_me` | A sentence or two that helps Claude judge your mail |
| `poll_minutes` | How often sources are checked |
| `llm.daily_call_limit` | Most Claude calls per day |
| `rules.vip_senders`, `rules.ignore_senders` | Always or never show mail from these |
| `rules.ignore_event_titles` | Calendar events to hide, such as lunch |
| `sources.gmail.actionable_only` | Hide mail that's only "maybe useful later" |
| `sources.outlook_calendar.only_if` | Show only meetings matching a title, your name, or that you organize |
| `sources.teams.group_chats` | `relevant` lets Claude pick what needs you in group chats, `mentions` shows only messages that name you |
| `sources.*.relay` | Set to `false` to ignore relayed Outlook mail, Outlook calendar or Teams data |
| `brief_enabled` | Turn on a morning brief by push |

Secrets go in `.env`, never in the config file. See [`.env.example`](.env.example). After changing
`.env`, run `docker compose up -d`.

## API

Every `/api` request except `/api/health`, `/api/in/...` and `/api/siri/...` needs `Authorization: Bearer <API_TOKEN>`.

| Method | Path | What it does |
|---|---|---|
| GET | `/api/items?min_priority=normal&status=new` | List items |
| POST | `/api/items/{id}/status` | Set `{"status": "done"}`, `"dismissed"` or `"new"` |
| POST | `/api/items/{id}/not-important` | Hide an item, and ones like it from then on |
| POST | `/api/items/{id}/merge` | Merge a pull request |
| POST | `/api/items/{id}/suggest-fix` | Suggest a fix for failing checks |
| GET | `/api/items/{id}/suggestions` | Earlier fix suggestions |
| POST | `/api/ask` | `{"question": "...", "history": [{"me": true, "text": "..."}]}` |
| GET | `/api/reminders` | The Reminders list |
| POST | `/api/reminders/{id}/done` | Tick one. A repeating one moves to its next time |
| GET | `/api/memory` | Facts, reminders, and items marked not important |
| DELETE | `/api/memory/{kind}/{id}` | Remove one. `kind` is `facts`, `reminders` or `feedback` (marked not important, which puts it back in the Inbox) |
| GET, POST | `/api/reports` | List reports, or add one: `{"title", "content", "source"}` (markdown) |
| POST | `/api/relay/outlook` | [Deliver Outlook mail, events and Teams messages](#relaying-outlook-and-teams) |
| POST | `/api/wow/report` | Run the auction house report now |
| GET, POST | `/api/brief/latest`, `/api/brief/run` | Read or write the brief |
| GET, POST | `/api/connectors` | List connectors, or add one: `{"type", "name", "link", "settings"}` |
| PUT, DELETE | `/api/connectors/{id}` | Change one (`enabled`, `name`, `settings`, `link`, `token`, or `forget_token` to go back to the one in `.env`), or remove one you added |
| POST | `/api/connectors/{id}/test` | Try it, with unsaved changes if given |
| POST | `/api/connectors/{id}/address` | Replace a private address |
| PUT | `/api/discord` | Choose the Discord channel for the auction house report: `{"webhook"}`, empty to forget it |
| POST | `/api/alerts` | [Put an alert in the Inbox](#alerts-from-your-own-server) |
| POST | `/api/in/{key}` | [Send an item in](#private-addresses) |
| POST | `/api/siri/{key}` | `{"say": "..."}`. Answers in plain text, ending in `?` if it needs a reply |
| POST | `/api/poll` | Check all sources now |
| GET | `/api/status` | Source health and Claude usage |

`/api/push/*` is used by the web app to manage notifications.

### Alerts from your own server

For anything that can send your API token, such as a backup script or a watchdog in n8n:

```sh
curl -X POST http://<server>:8787/api/alerts -H "Authorization: Bearer $API_TOKEN" -H "Content-Type: application/json" \
  -d '{"title": "Backup failed", "message": "Disk full", "source": "Backup", "priority": "high", "id": "backup"}'
```

It takes the same fields as a [private address](#private-addresses), plus `source`, the name shown on
the item. Give each kind of alert its own `id`, so a later "works again" replaces the failure. If you've
marked one done and it keeps coming, it stays quiet; after 12 hours without it, the next one is new again.

### Private addresses

Add a **Private address** on the Connectors page, then have any tool send it an item:

```sh
curl -X POST http://<server>:8787/api/in/<key> -H "Content-Type: application/json" \
  -d '{"title": "Washer done", "message": "Cycle finished", "priority": "normal", "id": "washer"}'
```

Only `title` is required. You can also send `url`, which adds an Open button. `priority` is `high`
(also sends a push), `normal` or `low`. Sending the same `id` again updates that item,
or brings it back if it changed or 12 hours have passed.

The address is shown once, so copy it then. If your public address is behind Cloudflare Access, tools
have to use the server's home network address, because Access blocks anything that can't sign in.

## Development

```powershell
python -m venv .venv; .venv\Scripts\pip install -r requirements.txt pytest
.venv\Scripts\python -m pytest
$env:DATA_DIR="data"; $env:API_TOKEN="dev"; .venv\Scripts\uvicorn app.main:app --port 8787
```

| Path | What's there |
|---|---|
| `app/main.py` | API and schedule |
| `app/assistant.py` | Ties sources, sorting, alerts and Claude together |
| `app/sources/` | One file per service. Add a new source here. `custom.py` has calendar links and feeds, `relay.py` has relayed Outlook and Teams |
| `app/connectors.py`, `app/settings.py` | The Connectors page and what it saves |
| `app/triage.py` | The rules, and the prompt for mail they can't settle |
| `app/memory.py` | Facts, reminders, and learning from "Not important" |
| `app/voice.py` | Conversations through Siri |
| `app/llm.py` | Runs Claude, enforces the daily cap and records usage |
| `app/notify.py`, `app/push.py` | Phone notifications |
| `app/wow.py`, `app/discord.py` | Auction house report |
| `app/web/index.html` | The whole web app, with no build step |

Every push to `main` runs the tests, builds the image and, if a deploy secret is set, tells the server
to pull it. If the tests fail, nothing ships.

This repo is public: use made-up names in tests, examples and screenshots.
