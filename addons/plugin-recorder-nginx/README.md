# Matrix Element Call Recorder — nginx edition 3.4.1-rc8

It integrates via the standard Element Web module API without forking or rebuilding the client, and leaves homeserver.yaml untouched.

An E2EE call recording button for Matrix Element Call in installations where Element Web sits
behind **your own nginx** (host or container) instead of Traefik. This is the nginx edition of
`addons/plugin-recorder` from [matrix-element-call-recorder](https://github.com/sljob/matrix-element-call-recorder).

Russian documentation: [README.ru.md](README.ru.md) · [START-HERE.ru.md](START-HERE.ru.md) · [CHANGELOG.ru.md](CHANGELOG.ru.md)

<img width="1888" height="766" alt="Screenshot 2026-12-01 162415" src="https://github.com/user-attachments/assets/7d318f87-5c3c-448c-9ab2-ecd2ebd3b0b0" />
<img width="1833" height="888" alt="Screenshot 2026-12-01 163048" src="https://github.com/user-attachments/assets/c326c4e6-5242-47fa-8466-37496bb010cb" />



## How it works

The recorder joins the call as a regular Matrix client with its **own E2EE keys** inside a headless
Chromium (Puppeteer) and captures the result with FFmpeg. Encryption is never bypassed on the
server: the bot is a full participant of the room, so its browser profile (E2EE keys) must survive
upgrades.

```
https://<DOMAIN>/recording/            button page and script
https://<DOMAIN>/recording/api/*       -> rec-controller:8765
https://<DOMAIN>/recordings/           recordings archive -> rec-portal:8899
http://127.0.0.1:18085/healthz         gateway health (local only)
```

## Security & Privacy Model

This add-on is designed to respect Matrix's end-to-end encryption (E2EE) threat model, user consent, and modern token-rotation standards:

* **No hidden server-side interception:** E2EE is never bypassed on the homeserver. The recorder joins the room as a regular, visible Matrix participant (`@recorder-...`) with a clear display name and avatar. Everyone in the call sees the bot in the room member list and call roster; if the bot is not in the room, it physically cannot decrypt or record anything.
* **Zero user `access_token` exposure:** Neither the recording controller (`/recording/api/*`) nor the archive portal (`/recordings/`) ever reads, transmits, or stores a user's personal Matrix `access_token`. The Element Web module exchanges a short-lived, single-use Matrix OpenID token (`X-Recorder-Openid`), verified via `/_matrix/federation/v1/openid/userinfo`, and issues an `HttpOnly`, `SameSite=Lax` portal session cookie. This makes the add-on compatible with Matrix token rotation (MSC3861 / MAS).
* **Least-privilege room checks & credentials:** Room membership, power-level checks (`RECORDING_MIN_POWER_LEVEL`, `RECORDINGS_MIN_POWER_LEVEL`), and room names are queried using dedicated recorder bot accounts whose passwords live in `0600` secret files (`/run/secrets/bot-N.password`). No `registration_shared_secret` or admin-level room power (`PL 100`) is required.
* **Standard Element Web integration:** Uses the official Element Web module API (`addRoomHeaderButtonCallback`) without forking or rebuilding Element Web, and does not modify Synapse's `homeserver.yaml`.


## Profiles

| Profile | What appears on the server | Needed beforehand |
|---|---|---|
| `gateway` | `record-plugin-static` container (nginx) + button static files + Element Web module | docker, Element Web |
| `full` | all of the above + `rec-controller`, `rec-portal`, `rec-publisher`, `rec-worker-N` | the same + plugin images and bot passwords |

### Available `install.sh` modes & options

| Flag | Description |
| :--- | :--- |
| `--check` | Dry-run validation: checks the deployment plan and blockers without making changes. |
| `--install` | Installs or upgrades the plugin containers and Element Web module. |
| `--verify` | End-to-end acceptance check across all components of the recording pipeline. |
| `--doctor` | Prints a read-only diagnostic report for troubleshooting without modifying the system. |
| `--save-images` | Finds or builds the required Docker images and exports them to a `.tar` file for transfer to another server. |
| `--import-secrets` | Finds existing bot passwords from legacy monolith or Traefik setups and saves them as `0600` files in `RECORDER_BOT_PASSWORD_DIR`. |
| `--sanitize` | Creates an anonymized copy of the package (strips answers, logs, and deployment IDs) safe for publishing. |
| `--uninstall` | Removes plugin containers and the Element Web module while preserving recorded files and bot E2EE profiles. |

Additional options: `--build-images`, `--image-source <auto|local|build|pull>`, `--install-profile <gateway|full|auto>`.

## Install

```bash
cp answers.example /root/answers.env && chmod 600 /root/answers.env
$EDITOR /root/answers.env            # DOMAIN, paths, bot passwords (files only)
bash install.sh --check   /root/answers.env
bash install.sh --install /root/answers.env
bash install.sh --verify  /root/answers.env
```

All settings live in the answers file. The bot authenticates **with passwords from files**
(`RECORDER_BOT_PASSWORD_FILES`); no access tokens or keys are passed during installation.

## What is new in 3.4.1-rc8

Two rc7 regressions fixed, and the parallel-recording patch is now in the shipped controller:

| Symptom | Cause in rc7 | Fixed in rc8 |
|---|---|---|
| `/recordings/` -> **500 Internal Server Error**, the archive is unreadable | `room_display_name()` read and wrote `_name_cache`, but the dict was never defined in `src/portal/index.py` -> `NameError` on the first row with a real `room_id` | `_name_cache` is declared; the page is rendered by `src/portal/recordings_page.py`; `index()` is wrapped in `try/except` and serves the pre-generated `index.html` instead of 500 |
| The archive page listed files instead of recordings | rc7 rendered one card per file | Monolith template: grouped by room (`room.json`, else `room_id`), one block per recording (`mp4+mp3+jpg`), inline player with poster, caption `date - duration - resolution - size - audio` |
| A second room could not record while the first was running | the `_reserved` patch lived in `state/build/`, while the runtime loaded the release copy of `controller/app.py` | the atomic reservation (`_reserved`, `ACTIVE_STATES`, `RESERVE_TTL`, `RESERVE_GRACE`) is patched inside `src/controller/app.py` itself |
| `--check` complained about unknown answer keys | `answers.example` still carried rc5 keys | the answers schema is checked by `tests/test_answers_schema_rc8.py`: only keys known to `installer/answers.py` are allowed |

Unit tests: 133 passed, 6 skipped (`python3 -m pytest -q tests`). Skipped are the tests that need
a live stand (nginx container, docker, Element Web, a real E2EE room).

## Upgrading from 3.4.1-rc7 (or older)

Just run `--install` again: the installer moves the module to the host and adds the bind-mount.
Rollback of the bind-mount:
`cp <compose.json>.recorder-plugin.bak <compose.json> && docker compose -p <project> -f <compose.json> up -d --force-recreate --no-deps element`.

## Publishing

Before uploading to GitHub run `bash install.sh --sanitize --out ../public-copy` — it produces an
anonymised copy (no answers files, logs, profiles, archives; deployment identifiers replaced) and
fails if any private data remains.

## Tests

```bash
python3 -m pytest -q tests
```

133 passed, 6 skipped (live nginx/docker/E2EE tests are skipped without a stand). Every rc8 fix
is covered by a regression: `tests/test_recordings_page_rc8.py`, `tests/test_portal_page_rc7.py`,
`tests/test_answers_schema_rc8.py`, `tests/test_parallel_rc4.py`.

## Authorship & AI Disclosure

* **Author & Maintainer:** [sljob](https://github.com/sljob) (system administrator). The author defined the architecture, security requirements, deployment workflow, and acceptance testing, and runs this add-on in production for their organization.
* **AI-Assisted Development:** Parts of the code, tests, and documentation were drafted with the assistance of LLMs under human supervision, review, and live testing.
* **Disclaimer:** This is an independent community project and is not affiliated with or officially endorsed by Element or the Matrix.org Foundation.

## License

See [LICENSE](LICENSE).
