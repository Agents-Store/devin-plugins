# Troubleshooting

| Symptom | Likely cause | What to do |
|---|---|---|
| `start` says the debugging port did not open in 2 minutes | the browser image is still starting on a loaded host, or the host kernel blocks a syscall under the default profile | read the browser container's log (`docker logs` on the id from `docker ps -a --filter label=rbo.session=<id> -q`); on an old kernel try once with `--seccomp-unconfined` and note why |
| `start` fails with "did not prove its login inside the container" | the screen did not answer 401 without the login and 200 with it on the loopback within 2 minutes (the image is slow to start, or the basic auth did not engage after an image or variable change) | nothing was exposed: no tunnel was started and the session was removed; retry once on a quiet host, then report it with the browser container's log |
| `start` says "a screen link needs a second lock" | no `--allowed-mail` was given | ask the person for the e-mail address they can read now and start again with `--allowed-mail`; `--password-only` only on the person's explicit say-so |
| `start` fails with "answered without the e-mail gate" | the public address reached the screen (a 401 from the screen, or another answer) instead of the tunnel's sign-in | the session was removed; report it, because the gate is the lock in front of the screen; check that the tunnel image is at least the pinned version |
| `start` fails with "never showed its e-mail gate" | the quick tunnel's name did not come up (000, 404, 502 or 530) within about 50 seconds | the tunnel and the session were removed; start again |
| The person gets no code | the address is wrong or not one of the allowed ones, the mail went to spam, or the browser is not interactive | check `rbrowser status <name>` for the allowed addresses; ask them to look in spam; a new session can allow another address |
| `start` fails with "refusing to leave it open" | the public address answered without a login | the session was removed; report it, because it means the basic auth is not in front of the tunnel |
| `start` fails with "never confirmed its login" | the quick tunnel's name did not come up (000, 404, 502 or 530) within about 50 seconds | the tunnel and the session were removed; start again; if it repeats, check the host's outbound access to the tunnel service |
| The person cannot open the link | a corporate proxy blocks the tunnel's domain, or the address was cut when copied | give the address on a line of its own; ask them to try a phone network; a new `start` gives a new address |
| The person sees the screen but the page is blank or slow | the screen streams video; a weak connection | ask them to close other tabs; the browser is capped at 4 GB and `--shm-size=1g` |
| `drive` prints `NOT FOUND` | the name is not the accessible name | run `drive <name> aria <region>` and read the real name; do not guess twice |
| `drive` prints `REFUSED` | the field takes a password, code, PIN or card number | ask the person to type it on the screen |
| `drive` prints `ERROR ... Timeout` | the page is still loading, or a dialog is open | `drive <name> shot now`, look at it, then `waitfor` a text or press Escape |
| `drive` prints `no tab whose address contains` | the person navigated away or the tab closed | `drive <name> tabs`, then pick another substring with `--tab` |
| `status` shows fewer containers than expected | a container exited | `stop` the session and start a new one; the person has to sign in again |
| Leftover containers after a crash | the session directory was deleted by hand | `rbrowser status` lists them as ORPHAN; `rbrowser stop --all-mine` (which also ends your other sessions) removes them by label |
