# Bumping the pins

Four things are pinned: the browser image, the tunnel image, the driver's node image and `playwright-core`. The
image tags are the defaults at the top of `scripts/rbrowser`; `playwright-core` is in `scripts/driver/package.json`
with its lock file. Look every version up on the vendor's page, never from memory.

| What | Where to look | Pin format |
|---|---|---|
| Browser: `lscr.io/linuxserver/chromium` | the image's tags on Docker Hub (`linuxserver/chromium`) and the repository `linuxserver/docker-chromium` (releases, README, Versions list) | `<app version>-ls<build>`, for example `227704bc-ls67`; the build number goes up on every weekly rebuild, so pin the `-ls` tag, not `version-...` or `latest` |
| Tunnel: `cloudflare/cloudflared` | the repository `cloudflare/cloudflared` (releases) and its Docker Hub tags | the release tag, for example `2026.12.0`; never below `2026.9.2`, the first release with `--allowed-mail` (the e-mail gate) |
| Driver: `node` | nodejs.org release schedule for the current LTS line, and the Docker Hub tags of the `node` image | an exact version with a distribution, for example `26.15.0-alpine3.25` |
| `playwright-core` | the npm registry page of `playwright-core` | an exact version, no range |

## Steps

1. Read the vendor's release notes for the jump (the browser image moved from a Kasm to a Selkies base in 2026; check
   the README's Versions list and the security page for changed variables).
2. Edit the default in `scripts/rbrowser` (or test first with `RBROWSER_BROWSER_IMAGE`, `RBROWSER_TUNNEL_IMAGE`,
   `RBROWSER_DRIVER_IMAGE`; an override must still carry a version tag).
3. For `playwright-core`: set the exact version in `scripts/driver/package.json`, then regenerate the lock file in an
   empty temporary directory: copy `package.json` there and run `npm install --package-lock-only --ignore-scripts`,
   then copy `package-lock.json` back. Check the `integrity` field is present.
4. Run `tests/plugins/remote-browser-ops/rbrowser.test.sh`, then one real smoke run: `rbrowser start --name bump --no-tunnel
   --url https://example.com/`, `rbrowser drive bump aria`, `rbrowser drive bump shot x`, `rbrowser stop bump`; once more
   with the tunnel and check the screen answers 401 without the login and 200 with it.
   When the tunnel pin changed, also start one session with `--allowed-mail someone@example.com` (a placeholder address;
   do not request a code) and check that `start` succeeds, which proves the public address still answers with the gate,
   then stop it.
5. Update the `[upstream]` block in `tests/plugins/remote-browser-ops/plugin-test.toml` (`reviewed` date, `pinned`
   versions), bump the plugin version in `plugin.json` and `marketplace.json`, add a `LEARNINGS.md` entry if anything
   behaved differently.
