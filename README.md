# Claude Assistant: a cheaper, Duet-style assistant

It watches Gmail, Google Calendar, Outlook mail and calendar, GitHub PRs and Asana, and messages you
when something needs you. It also writes a morning brief, answers questions about your day, and
suggests fixes for failing CI.

**Why it's cheaper than Duet:** plain code does all the watching. Claude only sees the few items
the rules can't settle:

| Work | Who does it | Cost |
|---|---|---|
| Checking sources every 20 min | Python and each service's API | no tokens |
| VIPs, newsletters, calendar conflicts, failing CI, due dates | Rules | no tokens |
| Emails the rules can't judge | Haiku, up to 25 per call | small |
| Morning brief | Sonnet, one call a day (or a plain digest, `brief_use_llm: false`) | small |
| PR fix suggestion, Ask tab | Sonnet / Haiku, only when you tap | on demand |

Every Claude call runs with no tools, no MCP servers and a short system prompt. There's a hard daily
cap (`daily_call_limit`), and the Status tab shows calls and tokens. Claude never sends, replies or
changes anything: every source uses read-only access.

## Setup on Unraid

### 1. Get the image and configure

GitHub Actions tests and builds the image on every push to `main` and publishes it to
`ghcr.io/frankzotynia10/claude-assistant` (public, so pulling needs no login). Nothing is built on
the server. The server only needs `docker-compose.yml`, `.env` and the data folder:

```sh
mkdir -p /mnt/user/appdata/claude-assistant
# put docker-compose.yml and scripts/set_env.sh in a folder, e.g. /mnt/user/appdata/claude-assistant-deploy
cp config.example.yaml /mnt/user/appdata/claude-assistant/config.yaml   # then edit it
./set_env.sh                                                             # prompts for secrets, writes .env
chown -R 99:100 /mnt/user/appdata/claude-assistant
docker compose pull && docker compose up -d
```

To update later: `docker compose pull && docker compose up -d`.

### 2. Claude (your subscription)

On any PC where you're signed in to Claude Code, run `claude setup-token` and put the token in
`.env` as `CLAUDE_CODE_OAUTH_TOKEN`. Calls count against your plan's limits, so keep
`daily_call_limit` modest until you see what it uses.

### 3. Google (Gmail and Calendar)

1. In [Google Cloud Console](https://console.cloud.google.com/), create a project and enable the
   **Gmail API** and **Google Calendar API**.
2. Under **OAuth consent screen**, choose External, add yourself as a test user, then **Publish app**
   (status "In production"). If you leave it in Testing, Google expires the sign-in every 7 days.
   You'll get an "unverified app" warning when you sign in. That's expected for your own app.
3. **Credentials → Create credentials → OAuth client ID → Desktop app**, and download the JSON.
4. On your PC: `pip install google-auth-oauthlib` then
   `python -m scripts.auth_google path\to\client_secret.json`.
5. Copy the `data\google_token.json` it creates into `/mnt/user/appdata/claude-assistant/`.

### 4. Microsoft (Outlook mail and calendar)

1. In the [Entra admin center](https://entra.microsoft.com/) → App registrations → New registration.
   Supported accounts: "any organizational directory and personal Microsoft accounts".
2. Under **Authentication**, turn on **Allow public client flows**.
3. Under **API permissions**, add Microsoft Graph delegated permissions `Mail.Read` and `Calendars.Read`.
4. Put the Application (client) ID in `.env` as `MS_CLIENT_ID`, restart, then run
   `docker exec -it claude-assistant python -m scripts.auth_microsoft` and follow the link.

A work Microsoft 365 account may block apps that its admin hasn't approved. If sign-in says admin
approval is required, that account needs your IT admin, or leave Outlook off.

### 5. GitHub and Asana

- GitHub: create a [fine-grained token](https://github.com/settings/personal-access-tokens) with
  read-only Pull requests, Commit statuses, Actions, Contents and Metadata access on your repos.
  Put it in `.env` as `GITHUB_TOKEN`.
- Asana: My Settings → Apps → Developer apps → personal access token → `ASANA_TOKEN`. Then set
  `asana.enabled: true`.

### 6. Phone: a home-screen app with push notifications

The web page installs as a home-screen app, and on iOS 16.4+ it gets real push notifications. No
Apple developer account or ntfy app is needed. It needs an **HTTPS** address:

1. Put the service behind a reverse proxy with a real certificate, e.g. a Nginx Proxy Manager proxy
   host `assistant.example.com` → `http://<server>:8787` with a Let's Encrypt cert and Force SSL.
   Every `/api` call needs the `API_TOKEN`, and the API docs pages are turned off.
2. Set `notify.public_url` in config to that address (it's also the contact Apple's push service sees).
3. On the iPhone, open the address in Safari → Share → **Add to Home Screen**, then open **Assistant**
   from the Home Screen, enter your `API_TOKEN`, and on the **Status** tab tap **Enable notifications**.

**Recommended: Cloudflare Access.** Proxy the hostname through Cloudflare, add a self-hosted Access
app that allows only your email, and set Cloudflare SSL to *Full (strict)* for that hostname. Then
fill in `cloudflare_access` in config so the app rejects anything that skipped Cloudflare.

ntfy keeps working alongside if `ntfy_topic` is set; clear it to use push only.

## API (for the future iOS app)

Every request except `/api/health` needs `Authorization: Bearer <API_TOKEN>`.

| Method | Path | |
|---|---|---|
| GET | `/api/items?min_priority=normal&status=new` | inbox |
| POST | `/api/items/{id}/status` `{"status": "done"\|"dismissed"\|"new"}` | |
| POST | `/api/items/{id}/suggest-fix` | PRs with failing CI |
| GET | `/api/items/{id}/suggestions` | |
| GET | `/api/brief/latest` · POST `/api/brief/run` | |
| POST | `/api/ask` `{"question": "..."}` | |
| POST | `/api/poll` | check sources now |
| GET | `/api/status` | sources, Claude usage |

## Develop locally

```powershell
python -m venv .venv; .venv\Scripts\pip install -r requirements.txt pytest
.venv\Scripts\python -m pytest
$env:DATA_DIR="data"; $env:API_TOKEN="dev"; .venv\Scripts\uvicorn app.main:app --port 8787
```

## Not yet

- Native iOS app: the API above is ready for it. It needs the Mac. Without a paid developer
  account, builds expire every 7 days.
- Fitness planning: the fitness database is a claude.ai connector, which this service can't reach
  yet. It needs a direct API or database address.
