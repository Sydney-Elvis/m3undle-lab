# m3undle-lab

Deterministic integration testing for [M3Undle](https://github.com/Sydney-Elvis/M3Undle),
built on [se-lab](https://github.com/Sydney-Elvis/se-lab).

The lab has one shared M3Undle instance. Automated suites use the host-network override;
`lab clients up` uses the bridge override, whose M3Undle address is fixed at `172.21.0.2`
because NextPVR caches the manually-added tuner IP.

## Quick start

```bash
git submodule update --init

# First-time environment setup (venv + dependencies) is se-lab's job, not
# duplicated here. See se-lab/README.md's Quick Start for the manual venv
# steps, or run `se-lab/scripts/setup_vm.sh --product-name m3undle
# --env-prefix M3UNDLE` on a fresh host (also runs a preflight check).

cp lab.env.example lab.env
# Set M3UNDLE_HDHR_ADVERTISED_BASE_URL to this host's LAN address.
./lab up main
./lab status
./lab down
```

`M3UNDLE_REPO_URL` is optional: the M3Undle plugin defaults it to the public upstream.
`M3UNDLE_LAB_ROLE` is deliberately unsupported; se-lab and this lab have one stack, not
srv1/srv2 dispatch.

Update the lab checkout with se-lab's shared `./lab sync` command. It fast-forwards the lab and updates its pinned
submodules; `--stash` preserves tracked local edits before updating. It does not advance submodules beyond the lab's pins.

Every new automated run saves its results in a separate directory under `$M3UNDLE_RUNTIME_DIR/artifacts/runs/` and prints
the summary path. Reports remain available after teardown:

```bash
./lab report latest
./lab report failed
./lab report failed --include-skipped
./lab report failed --from-run RUN_ID
```

The shared failure reporter can also read the older `artifacts/adhoc/results-*.json` files. Those files were overwritten
per suite and have no reliable run boundary; the separate directories used by new runs preserve their history.

## Current migration slice

The lifecycle commands are `build`, `pull`, `up`, `run`, `recreate`, `status`, and se-lab's
generic `down` — these bring up M3Undle itself (the product under test). `clients` is a
separate concept: the third-party downstream apps (Jellyfin, NextPVR) that consume
M3Undle's output, not M3Undle itself — see the "Provider simulator" section below and
`./lab clients --help`.

`build`/`up`/`run` share one build/deploy path: `<ref>` is resolved as a tag first, then a
branch, so `./lab up main`, `./lab up mybranch`, and `./lab up v1.0.0-beta.9` all work the
same way. `pull <tag>`/`up --pull <tag>`/`run --pull <tag>` instead pull the actual
published GHCR image for a release tag — a real, distinct check from building at that tag's
commit, since the two can diverge (a platform-specific build issue, a broken publish step).

`up` and `run` are two different jobs, not two names for the same thing:

- `up [ref] [--pull TAG] [--local]` builds/pulls if given a target (or reuses the currently
  deployed image if not), deploys, health-checks, and **leaves M3Undle running** — for manual,
  hands-on testing. Pair it with `./lab down` when you're done.
- `run [ref] [--pull TAG] [--local] [--no-deploy] [--only X] [--test-group G] [--case ID] [--keep]` is
  **only** about automated testing: deploys fresh, runs the selected suites, and always tears
  down afterward — pass or fail — unless `--keep`. `--no-deploy` reruns against the currently
  deployed image instead of rebuilding, but still redeploys fresh, still runs suites, and
  still tears down.

`run` saves the lab database before the suites and restores it afterwards, pass or fail, so your own
providers, profiles, mappings, settings and active profile survive. The suites themselves delete every
provider they find.

- With `--keep`, or if a run is killed, the saved setup stays in `saved-state/` in the runtime
  directory. The next `up`, `run`, `build` or `pull` restores it, discarding whatever is in the lab by
  then. `up --refresh` and `recreate` leave the test data alone.
- `--fresh` is a permanent reset: the lab is empty after the run too.
- `saved-state.previous/` holds the last setup that was restored, in case you need it.

A typical release flow, each step left running only long enough to check it, then torn down
by `run` itself:

```bash
./lab run mybranch              # branch under development
# ... merge to main ...
./lab run main                  # re-verify against main
# ... tag and let CI publish ...
./lab run --pull v1.0.0-beta.9  # final check against the actual published artifact
```

`lab run` executes every registered suite by default; use `--test-group` or `--only` to
narrow that selection, and `--case` to narrow further to one registered case id within
whatever suite(s) are selected (e.g. `--only auth-gate --case AUTH-03`). `tests/test_auth_gate.py`
is the first migrated suite: its registered `AUTH-01` through `AUTH-07` cases (plus
deterministic restoration) can be run with:

```bash
./lab run --fresh --only auth-gate
# Future ports may be selected as a group, for example:
./lab run --test-group core
# Or leave it running afterward to inspect a failure:
./lab run --only auth-gate --keep
# Or bring an instance up for manual testing instead of running suites at all:
./lab up main
./lab down
```

Jellyfin and NextPVR are registered as manual-only client plugins (no automated `verify()` —
se-lab falls back to checklist generation for them). Bringing them up alongside M3Undle:

```bash
./lab clients up                       # every registered client (jellyfin + nextpvr)
./lab clients up --profile jellyfin    # just one
./lab clients status                   # versions + rollback history
./lab clients reset --profile nextpvr  # wipe state, recreate clean
./lab clients down                     # stop/remove clients, M3Undle keeps running
```

`lab clients up/down/reset` switch the whole stack (M3Undle + selected clients) to the
bridge-network topology above, recreating the M3Undle container in the process — don't run
them while an automated suite run (host-network topology) is relying on it staying up. No
scenario matrix yet (one fixed config per client); the remaining frozen suites are still
follow-up work.

Since Jellyfin/NextPVR have no automated `verify()`, `./lab checklist [target]` generates a
working copy of `docs/checklist-template.md` — filled in with the currently deployed
image/commit/digest and the lab host — under `$M3UNDLE_RUNTIME_DIR/artifacts/checklists/`,
for a human to work through against `./lab clients up`.

## Passwords

M3Undle asks for a sign-in in the web UI and API and for a login on playback, from the first start. The lab handles that
in `m3undle_lab/access.py`:

- On an empty database, compose creates the administrator `labadmin` with the lab-only password in
  `docker-config/docker-compose.yaml`. Set `M3UNDLE_ADMIN_USER` and `M3UNDLE_ADMIN_PASSWORD` in `lab.env` to use your own.
- `./lab run` signs in and turns both locks off before the suites, so a suite that is not about passwords can call the API
  and play directly. If the lab database has an administrator the lab doesn't know, the run stops and says so.
- `./lab up` leaves M3Undle locked, as a new user finds it, and prints who to sign in as.
- A suite that needs a login uses `access.require_login()` and `access.allow_without_login()`. One that starts with an empty
  database or other settings uses `stack.restart()`, and calls `access.open_access()` when it is done.

Builds from before passwords were required start open. The lab detects that, so older versions still run, and suites for
newer features skip.

## What the suites cover

`./lab run` runs all of them. Nothing here needs a real provider, TV or app.

| Suite | What it covers |
| --- | --- |
| `first-run` | A new installation is locked everywhere, the setup code from the log creates one administrator, opening up needs a confirmation, and what the `M3UNDLE_ADMIN_*` and `M3UNDLE_AUTH_ENABLED` variables do. Uses an empty database |
| `upgrade` | The last release with a lineup, tuner and login, replaced by the build under test: locked afterwards, with the same channels, numbers, saved addresses and login. Pulls the old image; set `M3UNDLE_LAB_UPGRADE_FROM` for another version |
| `auth-gate`, `security` | The web UI sign-in and the playback login, on and off |
| `logins` | A profile per login, stream limits and their default, disabling one login, changing its password, and who is watching |
| `playback-port` | The port for use from outside serves playback only, always needs a login, and works behind a proxy, with the Xtream API and with generated HLS |
| `hdhr`, `hdhr-access` | HDHomeRun discovery, lineup and tuning; its own login switch and allowed networks |
| `profile-content` | Providers per profile, movie and series categories, shared groups, group order, and saving a group as shared |
| `profiles`, `multi-source`, `source-fallback` | Switching profiles, combined lineups, and backup sources (below) |
| `playback-contract`, `hls-movies`, `xtream` | Movies, episodes and the Xtream API; movies supplied as HLS from the M3U address, and that the HLS proxy only opens addresses it handed out |
| `stream-*` | Relaying, generated HLS, limits, cooldowns, diagnostics and health |
| `epg`, `build-epg`, `build-vod-series`, `lineup-protection` | Guide data, building without a download, and outages that must not change the lineup |
| `backup-restore`, `database-maintenance`, `encryption-rotation` | Backups, compacting and keys |
| `integrations`, `monitoring`, `notifications` | Jellyfin refreshes, metrics, email and Matrix |
| `simulator-run-mode` | The simulator itself |

Not covered, because it needs the real thing: provider quirks, how TVs, Jellyfin, NextPVR and IPTV apps react when a channel
switches to its backup, HDHomeRun discovery across a network, and a real reverse proxy or CDN.

## Provider simulator + test driver

`m3undle_lab/simulator.py` (`SimulatorInstance`) and `m3undle_lab/api.py` (`M3UndleClient`)
are ported from the frozen lab's harness — most suites need both. The simulator engine
itself (`provider_sim.py`) is a separate public product, not lab code:
[Sydney-Elvis/M3Undle-provider-simulator](https://github.com/Sydney-Elvis/M3Undle-provider-simulator).
Clone it and point `M3UNDLE_SIMULATOR_ENGINE_DIR` at the checkout in `lab.env`. Its local
backend also needs `jsonschema` in this lab's own `.venv` — installed automatically from this
repo's own `requirements.txt` if you use `se-lab/scripts/setup_vm.sh`; otherwise `pip install
-r requirements.txt` after se-lab's own setup.

```python
from m3undle_lab.simulator import SimulatorInstance
from m3undle_lab.api import M3UndleClient

sim = SimulatorInstance(fixture="fixtures/providers/provider-a.json", port=19001, bind="0.0.0.0",
                         public_host="http://host.docker.internal:19001")  # see note below
sim.start()
sim.wait_healthy()

client = M3UndleClient("http://127.0.0.1:8080")
client.setup(playlist_url=sim.playlist_url)   # full provider/profile/snapshot bring-up
client.get_stream_urls()                       # ready for streaming assertions
sim.stop()
```

**`public_host` differs by platform, and this matters more than it looks.** The simulator
needs to bind an address the *M3Undle container* can reach, not just the host. On real Linux
(srv1), `agent.container.get_docker_gateway("m3undle-lab_media")` — the bridge network's own
gateway IP — works, matching `get_docker_gateway()`'s documented behavior. On macOS with
Docker Desktop, that gateway IP is internal to the Desktop VM and does **not** route back to a
process bound on the actual host — use `http://host.docker.internal:{port}` instead (Docker
Desktop's own documented mechanism for exactly this). Verified for real on this Mac: the
gateway-IP approach failed with `Connection refused`; `host.docker.internal` worked end to
end (`M3UndleClient.setup()` completed, 3 channels selected, a real stream byte-fetched
through M3Undle from the simulator).

## Seed connection settings

Once an image with settings archives is deployed, a clean lab instance can be seeded from a
synthetic fixture without restoring mappings, users, history, or caches:

```bash
./lab run --fresh
./lab settings import fixtures/settings/lab-baseline.m3undle-backup
```

Create or refresh the fixture with `./lab settings export --out fixtures/settings/lab-baseline.m3undle-backup`.
The fixture must contain lab-only endpoints and synthetic credentials. Set one stable, lab-only
`M3UNDLE_ENCRYPTION_KEY` in `lab.env` before creating it, and keep that key unchanged while the
fixture is in use.

## Multiple sources

`multi-source` checks combined lineups with two provider simulators on one profile. `source-fallback` assigns backup
sources and checks which provider serves each viewer: when the primary fails, hangs, drops the connection, sends no media or
is at its stream limit, over TS and generated HLS, with several viewers, when the primary recovers, and after the
primary provider is disabled or deleted. It restarts the M3Undle container once.

`SRC-14` to `SRC-21` stop the primary while a channel is being watched: the viewer has to continue from the backup on the same
connection, without timestamps jumping back, whether the primary ends, goes silent or can't be reached. They also cover two viewers,
a primary that recovers, every source being down for a while, generated HLS, and a backup with other codecs.

Both ask the running build what it supports, so older builds skip, without failing, whatever they predate.

## Notifications suite (optional)

`tests/test_notifications.py` validates administrator notifications against real services: a pinned Synapse homeserver and a
pinned Mailpit SMTP server (`docker-config/notifications.override.yaml`, image versions and digests recorded there), plus an
in-process fault-injecting SMTP server for what a catcher cannot produce (a refused recipient, a dropped final acknowledgement,
an untrusted certificate, a server without STARTTLS). Every assertion comes from an independent observation: Mailpit's REST API
for email, and a second Matrix account reading the room. The default lab topology is unchanged; the fixtures are only started by
the suite (via `COMPOSE_PROFILES=notifications`) and are removed in its teardown.

Cases, registered as `NOTIF-01` … `NOTIF-08`:

| Case | What it proves |
| --- | --- |
| NOTIF-01 | EPG failure then recovery by authenticated STARTTLS email, one message per recipient, history says *Accepted* |
| NOTIF-02 | The same by Matrix, read back as a plain-text `m.notice` by an independent account; the bot device is discovered |
| NOTIF-03 | A refused recipient fails alone, the accepted one is sent once, an explicit retry re-sends only the failed one; the password reaches the server exactly as typed |
| NOTIF-04 | An untrusted certificate or a server without STARTTLS is refused before any credential is sent |
| NOTIF-05 | A dead homeserver retries by itself without delaying email, health or refresh; queued work survives restarts and is delivered exactly once |
| NOTIF-06 | Editing a method switches it off and clears its test; a removed recipient gets nothing; re-testing re-announces current state |
| NOTIF-07 | A restored instance keeps its setup but sends nothing until re-tested and resumed |
| NOTIF-08 | The Settings page renders real states without secrets; plain HTTP stays gated per setup |

The suite uses the lab-only environment `M3UNDLE_NOTIFICATIONS_ALLOW_INSECURE_MATRIX_HTTP=true` so the fixture homeserver can use
plain HTTP, and mounts a throwaway CA as the container's trust anchor. The CA publishes a CRL (served by the suite) because M3Undle
validates certificate revocation like any other check. Set a stable lab-only `M3UNDLE_ENCRYPTION_KEY` in `lab.env`; secrets cannot be
stored without one.

Setup generates a fresh CA, SMTP certificate and CRL before starting the fixtures on every run. These are disposable lab
credentials with a 30-day lifetime; existing files in the runtime directory are replaced so older runs cannot leave expired
TLS material behind. Production certificate and revocation validation remains enabled.
Each generated CA also has a unique issuer name, keeping the new CRL separate from prior runs in .NET's Linux CRL cache.

The certificate renewal regression test needs Python and OpenSSL, without starting Docker services:

```bash
python3 -W error -m unittest discover -s tests/unit -v
```

Run it like any other suite, for example `./lab run --only notifications`, or `./lab run --only notifications --case NOTIF-01`
for one case. The case logic lives in `m3undle_lab/notification_cases.py` and the fixtures in `m3undle_lab/notifications.py`. TLS/CRL generation and polling use se-lab's shared helpers; manual drivers should include `se-lab` on `PYTHONPATH`.

## Lineup protection suite

`tests/test_lineup_protection.py` replays the incident where a provider's panel changed URL, the old URL
stopped working for days, and the first successful refresh on the new URL wiped every mapped channel. It
pins the rule that a refresh must never destroy user intent: a provider outage, URL change, or bad
response must not cost mapped channels, groups, numbers or renames.

It uses the provider simulator on two ports (the "old" and "new" host) and changes what a running
simulator serves with a rewritten fixture plus `/debug/reload`; the generated fixture lives in
`fixtures/providers/generated/` (git-ignored, removed on teardown). It needs no encryption key except for
`LINEUP-09`, which skips without one. Cases share one provider and run in order, so a failure early skips
the cases that depend on it.

| Case | What it proves |
| --- | --- |
| LINEUP-01 | The old host going away makes every refresh fail and changes nothing: lineup and mapping untouched, provider reported unhealthy |
| LINEUP-02 | The provider reappearing on a new host adopts every existing channel: same ids, same mapping, same lineup |
| LINEUP-03 | A fetch returning 1 of 24 channels is held (`suspect`), the last lineup is kept, and the reason is reported |
| LINEUP-04 | The provider recovering restores everything without intervention |
| LINEUP-05 | An ordinary change (24 to 18 channels) applies at once and is fully reversible |
| LINEUP-06 | A shrink to 8 channels is held twice and accepted on the third matching refresh |
| LINEUP-07 | After that shrink, the provider restoring the full lineup brings every mapped channel back with its state, number and rename |
| LINEUP-08 | Repeated bad responses never wipe the lineup, and a healthy fetch resets the streak |
| LINEUP-09 | The same host move against a native Xtream provider |

Run it with `./lab run --only lineup-protection` (or `--case LINEUP-03` for one case).

## Before adding new lifecycle code here

This lab is meant to stay a thin consumer of se-lab — `commands.py` should be orchestration
(argument parsing, calling `agent.common`/`agent.suites`/registered plugins) plus real M3Undle
facts (ports, health paths, image names), not a second copy of subprocess/compose/env-loading
mechanism. Before adding a new one of those here, read se-lab's `docs/design.md` — specifically
its "Guardrail: Where New Lifecycle Code Belongs" section — and check whether `agent.common`,
`agent.suites`, `agent.status`, or an existing plugin ABC already covers it. This lab is currently
the reference example of that pattern working (a sister lab, family-librarian-lab, drifted from it
and an audit had to find and fix a real bug as a result) — keep it that way, and bump this lab's
se-lab submodule pin regularly so mechanism extracted from elsewhere actually reaches this repo.
