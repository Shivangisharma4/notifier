# LangChain Bug Issue Email Watcher

Continuously monitors `langchain-ai/langchain` on GitHub and sends an email as soon as a new **open** issue with the `bug` label appears.

## What it does

- Polls GitHub every 60 seconds (configurable).
- Filters to open issues with the `bug` label.
- Sends an immediate email alert for new matches.
- Persists state in `.state/` so restarts do not resend old alerts.
- First run creates a baseline and skips existing issues.

## Quick setup

1. Copy env template:

```bash
cp .env.example .env
```

2. Edit `.env`:

- `GITHUB_TOKEN`: GitHub token (recommended to avoid strict rate limits).
- `SMTP_*`, `EMAIL_FROM`, `EMAIL_TO`: your mail server credentials and recipient.

3. Test one cycle:

```bash
python3 watcher.py --once
```

If config is correct, it should create a baseline and exit.

4. Run continuously in terminal:

```bash
python3 watcher.py
```

## Run full-time on macOS (launchd)

Install as a background service that auto-restarts:

```bash
chmod +x install_launchd.sh
./install_launchd.sh
```

Check service:

```bash
launchctl list | grep com.langchain.bug-watcher
```

Stop service:

```bash
launchctl unload ~/Library/LaunchAgents/com.langchain.bug-watcher.plist
```

Logs:

- `logs/watcher.out.log`
- `logs/watcher.err.log`

## Optional flags

```bash
python3 watcher.py --help
```

Useful options:

- `--repo owner/name`
- `--label bug`
- `--poll-interval 30`
- `--once`
- `--bootstrap-notify` (send alerts for pre-existing matching issues on first run)
- `--github-skip-ssl-verify` (only if your machine has cert-chain issues)
