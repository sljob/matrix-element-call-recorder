
Getting Started: 3.4.1-rc8 (nginx edition)

Upgrading from any previous version (rc7 and older): --uninstall → --check → --install.
Data (recordings, bot profiles, passwords) is preserved during --uninstall.
What's fixed in rc8 — see CHANGELOG.md, first table.

1. Extract

tar xzf plugin-recorder-nginx-3.4.1-rc8.tar.gz
cd plugin-recorder-nginx-3.4.1-rc8

2. Answers file

The archive already includes a pre-configured stand answers file — answers.meet.env (configured for meet, 3 bots, STRICT_ACCOUNTS=true, passwords via files only). Only check TLS_CA_FILE (if your stand uses a custom CA — enter the path to .crt), nothing else needs to be changed:
nano answers.meet.env        # if necessary
chmod 600 answers.meet.env
answers.example is a neutral template for other servers. Keys from the old rc3 answers file that are no longer needed: CA_CERT_FILE (→ TLS_CA_FILE), TLS_CERT_FILE, TLS_KEY_FILE (the installer grabs the certificate from your nginx and does not copy it into the plugin).
Required in answers.meet.env:

Key	Value
DOMAIN	meet.example.org
PLUGIN_DIR	/matrix/recorder-plugin
ELEMENT_MODULES_HOST_DIR	/opt/<your-element-web-dir>/element-modules (host directory mounted into the Element Web container as /modules:ro; the installer automatically adds the rule to Element's compose.json)
ELEMENT_MODULE_PERSIST	true
RECORDER_BOT_COUNT	3
RECORDER_BOT_USERS	spk,spk2,spk3
RECORDER_BOT_PASSWORD_DIR	/root/recorder-secrets
RECORDER_BOT_PASSWORD_FILES	leave empty — the directory above is discovered automatically
RECORDER_BOT_PASSWORDS / _JSON	leave empty
RECORDER_BOT_PROFILE_DIR	/matrix/recorder-plugin/profile-spk (worker 1 — active profile with bot E2EE keys; workers 2–3 will create profile-spk-2, profile-spk-3)

Do not write passwords into the answers file. They belong in separate 0600 files (see step 3).

3. Password files — where to put them

install -m 700 -d /root/recorder-secrets
for i in 1 2 3; do
install -m 600 /dev/null /root/recorder-secrets/bot-$i.password
nano /root/recorder-secrets/bot-$i.password      # single UTF-8 line, no line breaks
done
ls -l /root/recorder-secrets/     # bot-1.password  bot-2.password  bot-3.password  (root, 600)
File order = RECORDER_BOT_USERS order: bot-1 → @spk, bot-2 → @spk2, bot-3 → @spk3.
If existing bot passwords were stored in the monolithic installer / Traefik plugin — let the installer find them automatically:
bash install.sh --import-secrets answers.meet.env
It will check: old answers*.env in /root and /matrix, worker-accounts.json in /matrix, /opt, /root, /srv, env of container recorder-p44 — and write what it finds into /root/recorder-secrets/bot-N.password (0600). If nothing is found — it outputs the command for step 3 and leaves existing files untouched.

4. Check and install

bash install.sh --uninstall answers.meet.env    # only if a previous version was installed (data is preserved)
bash install.sh --check    answers.meet.env     # there should be no blockers
bash install.sh --install  answers.meet.env 2>&1 | tee /root/install-rc8.log
Expected output in --check:
workers   :          3 (ports 8788..8790)
passwords :          3 of 3 · files
blockers 0 · warnings 0
When STRICT_ACCOUNTS=true (defaults to false in example; set to true on your stand), the installer logs in each bot using a temporary device RECORDER_PROBE_n, revokes the token, and only then proceeds. If a password is invalid — installation stops and prints the filename where it needs to be fixed.

5. Verify parallel recording

1. Two users open two different Element Call rooms.
2. Both click "Record". The button no longer invites all bots: the controller selects an idle worker, and on 403 responds with invite: <single mxid> — the button invites only that bot and retries the request.
3. Both workers record simultaneously: separate containers, ports, X displays, Pulse, and room-<sha256>/ directories.
4. docker ps | grep rec-worker — 3 containers; docker logs rec-worker-2 -f — second room.

6. Troubleshooting


Symptom	Cause	Action
Password file #N is missing	missing /root/recorder-secrets/bot-N.password	step 3
Multiple password sources specified: FILES, PASSWORDS	multiple keys populated	keep only one, set others to ""
@spk: Synapse rejected login	wrong password in bot-1.password	--import-secrets or edit manually
HTTP 429	Synapse rate-limit after repeated failed logins	wait 1–2 min, fix the password
not a room member	bot wasn't invited	the button handles this automatically; ensure you have invite permissions
no idle recorder	all workers are busy	wait for a recording to finish or increase RECORDER_BOT_COUNT
