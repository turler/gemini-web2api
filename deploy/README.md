# Deployment Checklist (**owner runs this**)

> **Important:** Owner runs this checklist manually on the target host. None of these commands are executed automatically by the repository or tests.

## Prerequisites

- The `brave-cdp-tunnel.service` user unit is already running and exposing Brave CDP on `http://127.0.0.1:19222`.
- Python 3.10+ is installed on the host.

## Step-by-step install checklist

1. **Create a virtualenv and install optional runtime packages (`httpx` and `websockets`):**

   ```bash
   python3 -m venv ~/venvs/gemini-web2api
   ~/venvs/gemini-web2api/bin/pip install --upgrade pip
   ~/venvs/gemini-web2api/bin/pip install httpx websockets
   ```

   If running from a checkout, also install the package in editable mode (or set `WorkingDirectory` to the repo root):

   ```bash
   ~/venvs/gemini-web2api/bin/pip install -e .
   ```

2. **Install and lock down the multi-account config:**

   ```bash
   mkdir -p ~/.config/gemini-web2api
   cp deploy/config.multi.example.json ~/.config/gemini-web2api/config.json
   chmod 0600 ~/.config/gemini-web2api/config.json
   ```

   Edit `~/.config/gemini-web2api/config.json` and replace `CHANGE_ME` in `"api_keys"` with a strong random API key.

3. **Install the systemd `--user` unit:**

   ```bash
   mkdir -p ~/.config/systemd/user
   cp deploy/gemini2api.service ~/.config/systemd/user/gemini2api.service
   ```

   Edit `~/.config/systemd/user/gemini2api.service` and replace `<venv>` with the absolute path to your virtualenv (for example `/home/<user>/venvs/gemini-web2api`).

4. **Reload systemd and enable the service:**

   ```bash
   systemctl --user daemon-reload
   systemctl --user enable --now gemini2api.service
   systemctl --user status gemini2api.service
   ```

5. **Verify health and account status:**

   ```bash
   curl -s http://127.0.0.1:18630/healthz
   curl -s -H "Authorization: Bearer <your-api-key>" http://127.0.0.1:18630/v1/accounts
   ```
