# Matrix Element Call + E2EE Recorder

[Русский README](README.ru.md)

**Version:** 0.2.0
## Choose Your Deployment Mode (Standalone Stack vs. Addons for Existing Servers)

Two deployment modes are supported:

**Standalone Stack** — install a complete new server (Synapse, PostgreSQL, Element Web/Call, LiveKit, Traefik, recording controller, worker pool, recordings portal and publisher). See [New installation](#new-installation):

```bash
cp answers.example /root/answers.conf
bash install.sh --check   /root/answers.conf
bash install.sh --install /root/answers.conf
```

**Addons for Existing Servers** — install only the directories under `addons/` into a server you already run, without touching its compose, Traefik configuration or homeserver.yaml:

| Addon | What it adds | Docs |
| --- | --- | --- |
| `addons/plugin-recorder` | E2EE recorder button + recordings archive for an existing Traefik-based server | [README](addons/plugin-recorder/README.md) |
| `addons/plugin-recorder-nginx` | E2EE recorder button + recordings archive for an existing server where Element Web sits behind your own nginx | [README](addons/plugin-recorder-nginx/README.md) · [START-HERE](addons/plugin-recorder-nginx/START-HERE.EN.md) |
| `addons/staff-directory` | Optional Staff (Сотрудники) directory: one bot and one private room | [README](addons/staff-directory/README.md) |

### Quick starts for existing servers

- **addons/plugin-recorder** (Traefik edition):
  ```bash
  cp answers.example /root/answers-plugin.conf && chmod 600 /root/answers-plugin.conf
  # edit /root/answers-plugin.conf: DOMAIN, PLUGIN_DIR, RECORDER_ACCOUNTS, RECORDER_PASSWORDS
  bash install.sh --check   /root/answers-plugin.conf
  bash install.sh --install /root/answers-plugin.conf
  ```
- **addons/plugin-recorder-nginx** (nginx edition):
  ```bash
  cp answers.example /root/answers.env && chmod 600 /root/answers.env
  # edit /root/answers.env: DOMAIN, paths, bot passwords (files only)
  bash install.sh --check   /root/answers.env
  bash install.sh --install /root/answers.env
  bash install.sh --verify  /root/answers.env
  ```
- **addons/staff-directory**: on a new server set `STAFF_DIRECTORY_ENABLED=true` in `answers.conf`; on an existing server run `bash addons/staff-directory/install.sh` or `bash addons/staff-directory/standalone.sh`.





Browser-based conference recording using Chromium, Puppeteer and FFmpeg. This release replaces encoded installer payloads with readable files downloaded from **sljob/matrix-element-call-recorder**. The recorder participates in the call as a Matrix client with E2EE keys; it does not break encryption.

## What this project does

An independent implementation for recording **audio and video** from E2EE Element Call/MatrixRTC conferences. The recorder joins the call as a regular participant with access to the encryption keys in headless Chromium; Puppeteer and FFmpeg capture and process the media. It is **not a built-in Element Call feature** and does not bypass encryption. See [my posts in Element Call recording issue #283](https://github.com/element-hq/element-call/issues/283) for background and architectural discussion.

<img width="1105" height="362" alt="image" src="https://github.com/user-attachments/assets/b44db679-7ed2-45bb-9564-eafc025c2c98" />

<img width="1908" height="694" alt="image" src="https://github.com/user-attachments/assets/8ea47731-82ee-47d7-b47c-d47df3148188" />

<img width="1883" height="937" alt="image" src="https://github.com/user-attachments/assets/298cd194-6b35-4fff-8d0b-b708c4ec28bf" />

- **Fast start.** In the author's observed deployments, the recorder bot typically joins and begins recording about **3–5 seconds** after Start is clicked. This is not a guaranteed SLA; server load and component readiness affect timing.
- **Who may start.** A room creator or a member with sufficient Matrix Power Level can start a recording; a Synapse server administrator can also start it while in a room with a conference. The room threshold is configurable in `answers.conf` via `RECORDING_MIN_POWER_LEVEL=50` by default. The actual room permissions are checked; a displayed role label alone does not grant permission.
- **Publication and playback.** Once capture and processing finish, the file is automatically published to a recordings archive associated with its room. The **Recordings** link beside the recording button opens `/recordings/` in a new browser tab. If sign-in is required, use the **same Matrix account** as Element; the archive has no separate account. This does not promise automatic single sign-on without re-entering credentials.
- **Access control.** Room administrators can view and download recordings **only from their authorized rooms**, where they remain members and meet the required Power Level. Synapse server administrators can access all recordings. Authorization is enforced both for the index and file requests: possession of a URL does not itself grant access. Current permissions, not merely the identity of the recording initiator, determine access.
- **Concurrent rooms.** A pool of independent recorder workers supports recording different rooms in parallel; configure the pool with `RECORDING_WORKERS` (example: 4). The author tested the deployed stack, but throughput depends on CPU, memory, and participant count.
- **Display-name search.** By default the generated Synapse configuration keeps the user directory private (`USER_DIRECTORY_SEARCH_ALL_USERS=false`): users are discovered by Matrix IDs, not by display name. Setting `USER_DIRECTORY_SEARCH_ALL_USERS=true` enables directory-wide display-name search, which increases account discoverability; review the organization's privacy policy before enabling it.

<img width="689" height="560" alt="image" src="https://github.com/user-attachments/assets/4fa86e30-c13f-4dca-9cac-d862c7ddd1ab" />


### Staff directory: optional at first install or standalone

Install the directory **separately** on an existing server without it (`addons/staff-directory/standalone.sh`), or select it for the **initial installation of a new server**. In the `answers.conf` copied from `answers.example`, set:

```ini
STAFF_DIRECTORY_ENABLED=true
```

To install **without** the directory, use `STAFF_DIRECTORY_ENABLED=false` (the template default) or omit the option. The Synapse admin token is requested interactively for the addon; **never store it in answers**. Do not rerun the main installer or modify the existing answers file on the current Cloud production server. The addon creates one bot and one private room; only invited members who join appear in the directory.

**Presence accuracy.** On the author's servers, Matrix presence generally works for Element Desktop and Element Web. In the tested Element X mobile scenario, Matrix presence sometimes reported `offline` despite activity, while LiveKit correctly detected participation in a video conference as busy. When presence is offline, the addon instead labels a device request to Synapse within the last 10 minutes **Recently online**. This is not exact online presence, proof of an unlocked screen, or evidence that someone is working from a phone: background sync can update the timestamp. The **last request: mobile / PC** label is inferred from the latest device and its User-Agent; unknown types are explicitly shown as unknown. The Element X presence behavior has been reported to its developers. [Recording issue #283](https://github.com/element-hq/element-call/issues/283) is about recording, **not a presence bug report**.

<img width="1496" height="217" alt="Screenshot 2026-10-13 173355" src="https://github.com/user-attachments/assets/a869e54a-edc2-43e7-bad4-37a38ea9d19a" />

### Authorship and AI assistance

**sljob** designed the requirements and architecture and is responsible for deployment, testing, and release decisions. The author has a Microsoft Server systems-administration background and had a little over a year of Docker and Ubuntu experience when developing the project over approximately three months. **LLM tools helped write scripts and documentation under human direction**; the author defined requirements, validated results, resolved failures, and decided what to publish. This is a transparent account of the workflow, not a claim that every line was written solely by AI or that Element/Matrix officially supports this solution. The author is proud of this independent implementation without making unverifiable claims of worldwide exclusivity.

This repository is successfully used on the production server in the author’s organization. That is, it is fully operational.

This repository is **not an official Element or Matrix release**. Screenshots and demo media can be added here later.

## New installation

Use a clean Ubuntu server. This is not an upgrade or a language-migration script for an existing installation. Python 3, OpenSSL and iproute2 must be available for preflight. The installer installs Docker/Compose when absent, pulls its pinned service images and builds custom recorder/controller components. Internet access to GitHub, package repositories and image registries is required.

1. Select a full 40-character commit SHA containing this source release.
2. Download and inspect `install.sh` and `answers.example` from that commit.
3. Copy the template to `/root/answers.conf`, set `SOURCE_COMMIT` to that SHA, fill domain, the **new server's local IP**, and TLS file paths. Use `INSTALL_LANGUAGE=en` or `ru` (default: ru). The example IP/domain must be replaced.
4. Run as root:

```bash
chmod 700 ./install.sh
chmod 600 /root/answers.conf
set -o pipefail
bash ./install.sh --check /root/answers.conf 2>&1 | tee /root/install-check.log
# Only after the check succeeds:
bash ./install.sh --install /root/answers.conf 2>&1 | tee /root/install.log
```

`--check` downloads/verifies the source snapshot and runs the existing preflight. It can create the generated-credentials sidecar next to answers.conf; it is not strictly read-only. Retain this private sidecar for retries. Never publish answers.conf, generated credentials, private keys, database dumps or recorder profiles.

`SOURCE_COMMIT` cannot be `main`, a short SHA or a tag. All files are downloaded from the same immutable commit. The GitHub manifest `installer/sources.json` lists SHA256 hashes; all listed files are checked before executing `installer/install.py`. Missing files, failed HTTPS or hash mismatches stop installation. Hashes catch corruption/inconsistent files; they are not an independent signature from a trusted third party. Review the selected commit.

## What is installed

Synapse, PostgreSQL, Element Web/Call, LiveKit, JWT service, Traefik, recording controller, worker pool, protected recordings portal and publisher. The supplied generation logic and fixes are preserved. `RECORDING_WORKERS` accepts 2 or 4. Image pins remain in the installation engine; do not substitute old incompatible image tags.

The recording UI and gallery follow `INSTALL_LANGUAGE`. Element's own UI language remains a client setting. Display-name search across the whole directory is disabled by default (`USER_DIRECTORY_SEARCH_ALL_USERS=false`); enable it explicitly if your organization accepts the discoverability trade-off. Language and the hard keys of the answers file are part of the installation fingerprint: changing hard keys and rerunning is not a supported migration (new default keys are exempt; see Security & Privacy Model).

Clients must reach the advertised media IP and ports (UDP 7882, TCP 7881; TURN UDP 3479/TLS TCP 5350 and configured relay UDP 30000–30020). Allow the required return traffic and verify routing. HTTPS success does not prove ICE/media connectivity. Trust your CA on client PCs, configure DNS and verify time synchronization separately. Private LAN IP preflight is retained; public NAT requires a separately reviewed configuration.

## Client-independent core and Element Module UI

The recording stack is **client-independent**: the controller, worker pool, publisher and recordings portal are ordinary Matrix services. Any Matrix client that can obtain a one-time OpenID token can drive them; nothing in the core depends on Element Web internals.

The Record/Stop button itself is a small **Element Web module** (`element-module/`) loaded through the **official Module API**: it is staged under `/modules/recorder/`, referenced by the `modules` entry of Element's `config.json`, and rendered through `api.extras.addRoomHeaderButtonCallback()` inside Element's own React tree. **Element Web HTML is never patched.** Consequences:

- The module is ESM with no bundler and no own React copy; it uses the host React (`window.React`) and Compound design tokens.
- The button only ever talks to same-origin relative paths (`/recording/api/*`, `/recordings/`), so it works behind any reverse proxy or domain.
- Element Web upgrades remain routine: no re-injection step exists, and the module survives container recreation because its files are bind-mounted read-only from the host.

## Security & Privacy Model

- **One-time OpenID authentication.** `/recording/api/*` and `/recordings/*` accept a **one-time Matrix OpenID token** (`X-Recorder-Openid`) verified against `/_matrix/federation/v1/openid/userinfo`. The user's `access_token` is never read, stored or forwarded by the recording stack; the browser only presents it to the homeserver itself to obtain the OpenID proof.
- **Signed portal cookie.** After verification the portal issues an `HttpOnly`, `SameSite=Lax` session cookie scoped to `/recordings`; a copied URL is not a capability and every file request is re-authorized against current room membership and power level.
- **No passwords in compose or env.** Service bot credentials live in `0600` files (`<INSTALL_DIR>/config/secrets/bot-N.password`) mounted read-only at `/run/secrets`; `--import-secrets` migrates passwords from an older installation into those files. Nothing secret is passed in argv.
- **Least-privilege bots.** Only the bot bound to the selected worker joins a recorded room, so a single bot never accumulates E2EE keys of all recorded rooms. Room permission checks run with that bot's service token; a browser-reported power level is never trusted on its own.
- **Atomic worker reservation.** Worker selection is reserved transactionally (`_reserved`, `ACTIVE_STATES`, `RESERVE_TTL`, `RESERVE_GRACE`) so parallel recordings cannot double-book a worker.
- **Privacy toggle.** `USER_DIRECTORY_SEARCH_ALL_USERS` defaults to `false`.
- **Soft migration.** `.installer-config-sha256` fingerprints only the hard keys; introducing new default keys (`SOFT_MIGRATION_KEYS` in `installer/install.py`) never invalidates an existing installation.
- **Pinned, hash-verified sources.** `--check`/`--install` download every file from one immutable commit and verify it against `installer/sources.json` before executing anything.

## Source layout

- `install.sh`: launcher. `--check`/`--install` download and SHA-256-verify the pinned sources; maintenance modes run locally.
- `installer/install.py`: readable installation engine (9 modes, config generation, compose, secrets).
- `installer/answers.py`, `accounts.py`, `import_secrets.py`, `sanitize.py`, `shell.py`: answers parsing/schema, bot account verification, password recovery, publication scrubbing, shared CLI helpers.
- `element-module/`: the Element Web module (official Module API) with its locale files.
- `src/`: final recorder worker, pool router, controller, recordings portal and publisher sources.
- `locales/ru.json`, `locales/en.json`: portal translations (English strings are canonical in code; Russian lives only in locale files).
- `installer/sources.json`: required file hashes.
- `tools/update-source-manifest.py`: syncs the manifest after reviewed source edits.
- `tests/`: offline unit tests (answers schema, accounts, parallel reservation, OpenID/portal security, recordings page, version consistency).

No application source is encoded, patched into HTML or decoded from Base64 at install time.

## CLI reference

`bash install.sh <mode> [answers] [...]` — modes:

| Mode | What it does | Changes the system? |
| --- | --- | --- |
| `--check` | Validation only: answers, TLS, ports, plan, blockers. Downloads/verifies the pinned sources first. | No (may create the generated-credentials sidecar) |
| `--install` | Full installation or update of the stack and the Element module. | Yes |
| `--verify` | Acceptance: HTTPS chain, module delivery, controller/portal availability. | No |
| `--doctor` | Read-only diagnostics of the answers and deployment state. | No |
| `--uninstall` | Removes containers and the systemd unit; keeps recordings, database and bot profiles. | Yes |
| `--save-images` | Saves all images into `.tar` archives for an air-gapped server. | Writes archives only |
| `--sanitize` | De-personalized copy of the package for publishing (requires `--out`). | No (writes to the target directory) |
| `--import-secrets` | Recovers bot passwords from an old installation into `0600` files. | Writes secret files |
| `--version` | Prints the installer version. | No |

`--check` and `--install` always fetch the pinned sources (`SOURCE_COMMIT` + `installer/sources.json`) from GitHub. Maintenance modes (`--verify`, `--doctor`, `--uninstall`, `--save-images`, `--sanitize`, `--import-secrets`, `--version`) run locally against the checkout and perform no network fetch.

Examples:

```bash
bash install.sh --version
bash install.sh --check   /root/answers.conf
bash install.sh --install /root/answers.conf
bash install.sh --verify  /root/answers.conf
bash install.sh --doctor  /root/answers.conf
bash install.sh --uninstall /root/answers.conf
bash install.sh --save-images /root/answers.conf /root/images
bash install.sh --sanitize --out /tmp/public-copy
bash install.sh --import-secrets /root/answers.conf
```

## Publishing this release (repository maintainer)

Copy **all contents** of the release ZIP into the repository root, preserving paths. Replace files listed as REPLACE and add NEW files in `GITHUB_PATHS.txt`. Keep existing LICENSE, contribution files and issue templates. No automatic GitHub commit is made by this package.

```bash
python3 tools/update-source-manifest.py
python3 tools/validate-sources.py
# Review your diff, then commit and push the complete release.
git rev-parse HEAD
```

Users paste the resulting SHA into their private answers.conf. Do not insert a commit's own SHA into the same commit: answers.example intentionally contains a placeholder. Publish sources and manifest together. Until this release is pushed, the current old repository commit will not work with the new launcher because required files are absent.

`config/index.html` and `config/record-button.js` from the old repository are not consumed by this installer: the recording button is an Element Web module loaded through the official Module API; Element HTML is never patched. Do not publish private production files as replacements.

## Verification limits

Bash/Python/JavaScript syntax, extraction equivalence and manifest consistency were checked. The launcher was tested against an in-memory GitHub response fixture for successful verification and corrupt-file rejection. No fresh Ubuntu/Docker deployment or real conference was performed in this environment. Validate a two-PC call, recording stop/finalization, MP4/MP3 playback, access restrictions and both languages before release to production.

## Optional staff directory — 0.1.6

Server-only addon: no endpoint agents. Creates one non-admin bot and one private, intentionally unencrypted Staff (Сотрудники) room. Only joined room members are listed; the admin invites employees. The bot does not join other chats or calls. Only bot PL100 can post messages/reactions. Room admin PL99 can invite employees, but cannot post or change state requiring PL100. Root/Synapse server admin powers remain unaffected.

### New server installation
```ini
STAFF_DIRECTORY_ENABLED=false
```
In answers before first installation: false/omitted skips the addon; true installs after the main stack succeeds. The bootstrap validates selection before the main engine; --check creates no accounts/rooms. DOMAIN/INSTALL_DIR come from answers. Interactive domain confirmation and hidden administrative access token input are required. Never put tokens in answers. Requires Python>=3.10, systemd>=250 with systemd-creds/systemd-run/systemd-analyze. No automatic OS upgrades.

### Existing server without the addon

Run `bash addons/staff-directory/install.sh` from a complete local checkout, or the self-contained standalone.sh in that directory. Never rerun the main installer on production or edit immutable answers.conf. Adds only three addon directories (/opt, /etc, /var/lib/matrix-staff-directory) and three systemd services, without restarting existing containers or changing compose, ports or recorder profile. Requires existing compose.json, CA and synapse/jwt/livekit services. New Matrix bot/room creation is not transactional: after failure new entities may remain; encrypted progress.cred records their IDs for recovery. Configured addons are not overwritten. Multiple independent bot/room instances on one server are not supported.

### Status and device origin

Busy: recognized LiveKit ACTIVE. Online/away: Matrix presence. Otherwise recent local device timestamp within600s gives recently online; expired activity with offline presence gives offline according to Matrix; errors show unknown. Each line includes last request origin: mobile/PC. Select maximum last_seen_ts, excluding dehydrated devices. User-Agent classification is a heuristic, not a device-name guess. Unknown clients are labelled unknown; equal timestamps with distinct recognized types are labelled multiple device types. Background sync counts: this is not call-device detection, attention, screen-lock detection or proof of remote working.

Intervals: publisher/presence5s, LiveKit adapter5s, device collector15s. Recent window10min. Server timestamp updates, API time and client delivery add latency: no real-time guarantee. For N members, up to12N presence+4N device requests per minute plus LiveKit. A publication changes when the result changes or on the15min heartbeat, not every5s. A timestamp older than20min is stale. API failures/large membership increase cycle time; monitor load. Services run as root and Docker adapter access is root-equivalent.

### Credentials and disabling

Bot/admin tokens and LiveKit secrets use encrypted systemd host-key credentials (not TPM). Collector gets admin; publisher gets bot/LiveKit only. This is a full Synapse admin token, not a read-only scope; use an independently revocable session. Encryption at rest does not protect against root/process compromise. The host key is separate at /var/lib/systemd/credential.secret; do not transplant .cred files between servers. config.json contains no tokens.

Disable only addon: `bash /opt/matrix-staff-directory/disable-addon.sh`. Bot/room/history remain. Not a transactional Matrix rollback. Do not remove state directories or rerun the main stack installer after addon failure.

### Validation status

Operator confirmed Cloud INSTALL OK and patch26 on13 October2026: ROOM OK, fresh collector, VERIFY OK readback and three active services. Desktop/mobile classification worked. Earlier Meet status logic passed4/4. Cloud four-stage acceptance has not been supplied; no fresh VM deployment with STAFF_DIRECTORY_ENABLED=true was performed. New0.1.6 first installation creates bot-only permissions directly and is tested programmatically, not claimed fully end-to-end-tested. Optional acceptance: `bash addons/staff-directory/acceptance.sh` as root with interactive terminal (message/call/leave/disconnect all account devices10–15min). Do not reinstall or reapply patch26 on current Cloud.

patches/26_cloud_acl_origin_fast.sh preserves the successfully applied patch for ORIGINAL unmodified Cloud0.1.5 only. It uses admin self-demotion before bot ACL changes because equal-power users cannot demote each other. Not a standalone installer or a repeatable migration; new0.1.6 provisioning does not need this step.

SOURCE_COMMIT must identify the complete source commit. Publication is not proof of fresh-VM validation. Addon status text is currently Russian, independently of INSTALL_LANGUAGE. Desktop publication guide: addons/staff-directory/GITHUB-DESKTOP.ru.md.


