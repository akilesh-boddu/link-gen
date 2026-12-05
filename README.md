# Repository Deployment Bot

A Discord bot that builds a GitHub repository and deploys it to **Surge**, **Cloudflare Pages**, and **Wasmer Edge**. It posts the actual URLs returned by each provider after the deployment finishes.

## Default source

`https://github.com/akilesh-him/abyss`

Use `/cmds repo` in Discord to change the source repository without editing code.

## What it does

- Clones the selected GitHub repository.
- Runs `npm ci` and the repository's build script (and its test script when present).
- Deploys the same `dist/` output to Surge and Cloudflare Pages.
- Deploys the repository's Wasmer package using its `wasmer.toml` manifest.
- Creates a fresh Surge subdomain and Cloudflare preview branch on each run.
- Publishes a new Wasmer package version on each run and reports its versioned URL when the CLI returns one. The stable Wasmer app URL is included separately.
- Posts success/failure for each provider only after the run completes.
- Runs automatically every 2 hours by default.

## Existing environment

Keep your existing `.env` file. Do not commit it. The bot reads these values:

- `DISCORD_TOKEN`
- `SURGE_TOKEN`
- `CLOUDFLARE_API_TOKEN`
- `CLOUDFLARE_ACCOUNT_ID`
- `WASMER_TOKEN`

Optional:

- `SOURCE_REPO` (defaults to the Abyss repository)
- `CLOUDFLARE_PROJECT` (otherwise read from `wrangler.jsonc`)
- `WASMER_OWNER` and `WASMER_APP_NAME` (otherwise inferred from `wasmer.toml`)
- `ANNOUNCEMENT_CHANNEL_ID` (set automatically by `/cmds setup`)
- `DEPLOY_INTERVAL_MINUTES` (defaults to `120`)
- `BUILD_TIMEOUT_SECONDS` (defaults to `1800`)
- `DEPLOY_TIMEOUT_SECONDS` (defaults to `600`)
- `ADMIN_PASSWORD`, `PUBLIC_API_URL`, `WISP_URL`, `PORT`

The bot does not need a GitHub Actions token or workflow dispatch. Git clone access must be available to the deployment host; private repositories require a suitable authenticated clone URL or a separate GitHub credential setup.

## Discord commands

- `/cmds setup channel:#deployments` — select the announcement channel.
- `/cmds repo repository_url:https://github.com/owner/repo` — choose the source repository.
- `/cmds deploy` — run a deployment immediately.
- `/cmds status` — show the latest run and provider links.
- `/cmds pause` and `/cmds resume` — control the 2-hour schedule.

Only members with Manage Server or Administrator permission can use these commands.

## Run

Requires Python 3.10+, Git, Node.js/npm, and network access. The Wasmer CLI is installed automatically on the first Wasmer deployment if it is not already present.

```bash
pip install -r requirements.txt
python bot.py
```

The service exposes `/healthz` for host health checks.

## Notes

- Provider account limits, quotas, project settings, and permissions still apply.
- Cloudflare Pages preview URLs are associated with the generated branch; the production project URL remains separate.
- Wasmer keeps the app's stable URL while each package deployment can have a separate versioned URL.
- A failed provider is reported as failed; the bot never fabricates a URL.
- Do not paste tokens into Discord or commit `.env`.
