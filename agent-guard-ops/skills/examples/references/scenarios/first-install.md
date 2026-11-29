# First install on a machine

Goal: the guards run with the values of this machine, not only with the built-in defaults.

1. Enable the plugin (`claude plugin install agent-guard-ops@agents-store-claude-plugins`, or `/plugin`). Claude Code asks for the four options in the enable dialog; to see or change them later run `claude plugin configure agent-guard-ops` (it asks, because it rewrites the guard's own options). An empty answer is valid.
2. List where production lives: the application folders and compose directories of this machine, as absolute paths. Do not list a home directory or `/`: the system paths and the home are guarded already. Example: `/srv/<app>`, `/srv/<app-db>`.
3. List your own domains as suffixes (`example.com` covers `api.example.com` and every deeper subdomain) and the exact hosts of your own APIs (`deploy.example.org`).
4. Keep `long_running_hours` at `6` unless containers of other projects here are started and stopped by hand more often than that.
5. Check: the answers are stored in the user's `settings.json` under `pluginConfigs["agent-guard-ops@agents-store-claude-plugins"].options`. In a new session, a harmless write to a production path must ask:

   ```text
   echo test >> /srv/<app>/.guard-probe
   ```

   Do not run the line. Send it to the hook as a JSON payload instead:

   ```bash
   printf '%s' '{"tool_name":"Bash","tool_input":{"command":"echo test >> /srv/<app>/.guard-probe"}}' \
     | CLAUDE_PLUGIN_OPTION_PRODUCTION_PATHS='["/srv/<app>"]' bash hooks/guard-bash.sh
   ```

   Expected: a JSON answer with `"permissionDecision": "ask"`. The same payload with a path outside the list gives `{}`.
