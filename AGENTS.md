# Repository guidelines

## Run and verify

- From the repository root, use Python 3.14+ and `uv`. `./bootstrap.sh` creates missing `.env`, `codebase_configs.json`, and `user_mapping.json` from their examples and exits on that first run so you can configure them. With local config in place, run `uv run main.py`.
- Full suite: `uv run python -m unittest discover -v`. One test: `uv run python -m unittest tests.webhook.test_app.WebhookTest.test_health_and_build_start_dispatch -v`. No repo-configured lint, formatting, or type-check step.
- Mock Jenkins, Feishu, GitHub, and model calls; tests that need Git use temporary repositories. Use FastAPI `TestClient` as a context manager to exercise lifespan, and mock its config loading instead of relying on local files. `tests/test_imports.py` checks that importing the app requires no config or credentials; keep service initialization lazy.

## Runtime paths and invariants

- `main.py` delegates to `app/bootstrap.py`, which starts `app.webhook.app:app` in a background thread (port `8000` by default) and runs Feishu's WebSocket client. Feishu message/card events go to `app/lark/handlers.py` via the long connection; `/health` checks only the HTTP server, not Feishu or Jenkins.
- Feishu chat and Jenkins failure diagnosis both use **DevOps V2** (`app/lark/conversation.py` → `app/agents/devops/v2/claude_session.py`); V3 is a standalone harness (see `app/agents/devops/v3/README.md`). Chat turns have no intent classifier: Claude receives the raw message and binds Jenkins evidence itself through the read-only `jenkins` tool; packaging runs only for an explicit `/build <alias>`. Jenkins HTTP routes dispatch through `app/lark/callback.py`. Keep external calls in their adapters and blocking Git/Jenkins/Feishu calls off the async event loops.
- Failure callbacks diagnose the event's exact `build_number`. Build-start DDL review runs only at `CHECKOUT_COMPLETED` and uses that build's `changeSet`/`changeSets`; preserve duplicate-callback handling. Rebuild tracking follows the queue into its resulting build and resolves the card only on `SUCCESS`.
- `WEBHOOK_TOKEN`, when configured, is sent as `X-Webhook-Token`; existing Jenkins routes accept requests without a token when it is unset. `app/config.py` caches settings, so restart after config edits and clear that cache in tests that change its inputs.

## Local config and Docker

- Keep real `.env`, `codebase_configs.json`, `user_mapping.json`, and runtime logs out of commits and secrets out of logs. For `github_repository` projects, map GitHub `author.id` to a Feishu ID in `user_mapping.json`; `GITHUB_TOKEN` authenticates the commit lookup, not `git fetch`.
- `docker compose up --build` mounts local config and `logs/`, but no codebase clones. Mount full clones (including `.git`), set `project_path` to the container path, and make the repository writable by the container's `app` user for `git fetch`. Keep `BUILD_TRACKER_DB` (default `logs/builds.sqlite3`) on a persistent mount.

Use the repository's concise `feat:`/`fix:` commit titles. For PRs that change visible Feishu cards, include screenshots.
