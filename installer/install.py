#!/usr/bin/env python3
"""Monolithic installer for the Matrix Element Call recorder stack.

Backport 0.2.0-rc1 of addons/plugin-recorder-nginx 3.4.1-rc8.

Modes (run via install.sh):
  --check           validation only: plan and blockers. Changes nothing.
  --install         fresh installation or update.
  --verify          acceptance: every point of the record button chain.
  --doctor          read-only diagnostics.
  --uninstall       remove containers and the module; recordings and bot
                    profiles are kept.
  --save-images     save all images into .tar archives for another server.
  --sanitize        de-personalized copy of the package for publishing.
  --import-secrets  recover bot passwords from an old installation into
                    0600 files.
  --version         print the installer version.

Architecture and security rules enforced here:
  * Element Web integration uses the official Module API (element-module/
    mounted at /modules plus a "modules" entry in config.json); Element Web
    HTML is never patched.
  * /recording/api/* and /recordings/* accept a one-time Matrix OpenID
    token (X-Recorder-Openid) plus an HttpOnly SameSite=Lax cookie. The
    user access_token is never read, stored or forwarded by the stack.
  * Service bot credentials live in 0600 files (config/secrets/bot-N.password)
    mounted at /run/secrets; no password appears in compose.json or in
    container env.
  * The config fingerprint (.installer-config-sha256) ignores keys listed in
    SOFT_MIGRATION_KEYS, so introducing new default keys does not invalidate
    an existing installation.
"""

import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

SOURCE_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

import answers as answers_mod          # noqa: E402
import sanitize as sanitize_mod        # noqa: E402
import import_secrets as secrets_mod   # noqa: E402
import accounts as accounts_mod        # noqa: E402

VERSION = (SOURCE_ROOT / "VERSION").read_text(encoding="utf-8").strip()
os.umask(0o077)

# Keys introduced after the first release with safe defaults. They are
# excluded from the install fingerprint so that adding a new default key
# never forces (or blocks) an existing installation; a hard key change still
# stops the installer with an explicit error.
SOFT_MIGRATION_KEYS = (
    "USER_DIRECTORY_SEARCH_ALL_USERS",
    "ELEMENT_MODULE_LEGACY",
    "OPENID_VERIFY",
    "RECORDINGS_MIN_POWER_LEVEL",
    "RECORDINGS_LOCALE_DIR",
    "PORTAL_COOKIE_SECURE",
    "RECORDINGS_LOCALE",
    # Nextcloud zero-copy recording export (soft migration, defaults are safe):
    "NEXTCLOUD_EXPORT_ENABLED",
    "NEXTCLOUD_RECORDINGS_PATH",
    "NEXTCLOUD_CONTAINER_NAME",
    "NEXTCLOUD_SCAN_TRIGGER_PATH",
    "NEXTCLOUD_RETENTION_DAYS",
    "NEXTCLOUD_UID",
    "NEXTCLOUD_GID",
    # SOURCE_COMMIT (the published sources revision) is updated by the release
    # workflow on an existing installation; that is an update, not a config
    # change, and must not trip "config fingerprint mismatch".
    "SOURCE_COMMIT",
)

# Keys whose real value is resolved (or generated) into 0600 files during
# prepare_secrets() and written back into the answers object. Their answers
# value is empty or ignored (the secret file wins), so including them in the
# fingerprint would make every re-run compare a generated value against the
# file's empty placeholder and fail with "config fingerprint mismatch".
GENERATED_KEYS = ("POSTGRES_PASSWORD", "LIVEKIT_KEY", "LIVEKIT_SECRET")

OFFICIAL_IMAGE_DEFAULTS = {
    "ELEMENT_WEB_IMAGE": "docker.io/vectorim/element-web@sha256:7050130b263bbcf0e4ad8da875a2821cd89dc55b2f04e93aaa13f682d013019e",
    "ELEMENT_CALL_IMAGE": "ghcr.io/element-hq/element-call@sha256:6c4563f42365bf7361f976e71304eb1e8574ef10a228b5524712b5c077f8b5ac",
    "SYNAPSE_IMAGE": "docker.io/matrixdotorg/synapse@sha256:78de1d10bef02e375f861d1cc99f8bedd9381d4f9083ea8b2c22a053477b205f",
    "POSTGRES_IMAGE": "postgres@sha256:6c538e7206ea40ff740ef27883529390a690b6ead6ba96b44c67a9f7c638e8fd",
    "LIVEKIT_IMAGE": "livekit/livekit-server@sha256:e37d68f172556d02aa77968b9fc55ef481468c0315fa38e4fa6c56ce72e3a815",
    "TRAEFIK_IMAGE": "traefik@sha256:1c32e7c368204fd72812152ebdd2ac0425993df6fd982317deb02e48f2d5423c",
    "JWT_IMAGE": "ghcr.io/element-hq/lk-jwt-service@sha256:822f0c03a3bdd924da92afc2e8ec59de5dda17af42d32e71e11f269c3517abf7",
    "ADMIN_IMAGE": "etkecc/synapse-admin@sha256:797327e3c77ab811066609d9e73ad4dbe8f6d17de8d6608d1bfdb80bf823dc69",
    "NGINX_IMAGE": "nginx@sha256:f91bdb7aee4cba26f89b1c5c3aa12742ec3c91c6d70fd7007c6dc797e9676c45",
}

MODULE_KEY = "io.github.matrix-element-call-recorder"
MODULES_REL = "modules/recorder/index.js"

# Doc/example files that deploy() copies into <INSTALL_DIR> when present but
# whose absence must not abort --install (older SOURCE_ROOT layouts and older
# network-bootstrap manifests do not carry them).
OPTIONAL_SOURCE_FILES = ("answers.example",)


def fail(message):
    raise SystemExit("ERROR: " + str(message))


def run(args, **kwargs):
    args = list(args)
    print("+", " ".join(str(a) for a in args[:6]), flush=True)
    return subprocess.run(args, check=True, **kwargs)


def output(args):
    return subprocess.check_output([str(a) for a in args], text=True).strip()


def write(path, text, mode=0o600):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    p.chmod(mode)


def jwrite(path, data, mode=0o600):
    write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", mode)


def source_text(path):
    return (SOURCE_ROOT / path).read_text(encoding="utf-8")


def copy_source(rel, root):
    """Copy a file — or a whole directory, recursively — from the repository
    into the deployment tree.

    `rel` and `root` may be str or Path: callers on Windows and in unit tests
    pass plain strings, and `str / str` would raise TypeError. Copied
    directories (installer/, locales/, tools/) land with 0755 directories and
    0644 files regardless of the umask, byte-identical content, and no
    __pycache__ junk.
    """
    src = Path(SOURCE_ROOT) / rel
    dst = Path(root) / rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    # Optional files that may be absent from SOURCE_ROOT (e.g. a network
    # bootstrap manifest that predates them): copy them when present, fall
    # back to the installer wrapper for install.sh, and never crash --install.
    if not src.exists():
        if rel == "install.sh":
            wrapper = os.environ.get("INSTALLER_WRAPPER_PATH")
            if wrapper:
                src = Path(wrapper)
            else:
                print("SKIP: install.sh not found in SOURCE_ROOT, and INSTALLER_WRAPPER_PATH not set", flush=True)
                return dst
        elif rel in OPTIONAL_SOURCE_FILES:
            print("SKIP: optional file not present in SOURCE_ROOT: " + str(rel), flush=True)
            return dst
        else:
            raise SystemExit("Runtime file missing: " + rel)
    if src.is_dir():
        if dst.is_dir():
            shutil.rmtree(dst)
        elif dst.exists():
            dst.unlink()
        shutil.copytree(src, dst,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        for item in dst.rglob("*"):
            item.chmod(0o755 if item.is_dir() else 0o644)
        dst.chmod(0o755)
        return dst
    shutil.copyfile(src, dst)
    dst.chmod(0o600 if str(rel).endswith((".py", ".js", ".json")) else 0o644)
    return dst

# --------------------------------------------------------------------------
# answers + fingerprint (soft migration for new default keys)
# --------------------------------------------------------------------------
def load_answers(path):
    a = answers_mod.Answers.load(path)
    for key, value in answers_mod.DEFAULTS.items():
        a.setdefault(key, value)
    # Pinned official images: the old installer applied these via
    # cfg.setdefault before building compose. Without them every service
    # would end up with an empty "image" key and
    # `docker compose config` would fail with
    # 'service "admin" has neither an image nor a build context specified'.
    for key, value in OFFICIAL_IMAGE_DEFAULTS.items():
        a.setdefault(key, value)
    for note in a.notes:
        print("NOTE:", note, flush=True)
    return a


def validate_images(a):
    """Every deployable service needs a non-empty image reference."""
    for key in OFFICIAL_IMAGE_DEFAULTS:
        if not a.raw(key):
            fail(key + " is empty: it would produce a compose service without an image."
                 " Restore the pinned default or set a digest-pinned image in answers.conf.")


def fingerprint(cfg):
    """Stable fingerprint of the answers that matter for re-install safety.

    SOFT_MIGRATION_KEYS are excluded: introducing a new default key must not
    invalidate an existing installation (soft migration). GENERATED_KEYS are
    excluded as well: they are resolved into 0600 secret files at install
    time, so their answers value does not identify the installation.
    """
    excluded = set(SOFT_MIGRATION_KEYS) | set(GENERATED_KEYS)
    reduced = {k: v for k, v in sorted(cfg.items()) if k not in excluded}
    return hashlib.sha256(json.dumps(reduced, sort_keys=True).encode()).hexdigest()


def check_install_marker(root, cfg, creating=False):
    """Validate .installer-config-sha256; migrate old formats transparently."""
    marker = root / ".installer-config-sha256"
    release_marker = root / ".installer-release"
    expected = fingerprint(cfg)
    if not marker.is_file():
        if creating:
            marker.parent.mkdir(parents=True, exist_ok=True)
            write(marker, json.dumps({"v": 2, "fingerprint": expected}) + "\n")
        return
    if release_marker.is_file() and release_marker.read_text().strip() != "v2":
        fail("The v2 installer cannot overwrite a legacy/production installation")
    stored = marker.read_text().strip()
    try:
        stored = json.loads(stored).get("fingerprint", "")
    except ValueError:
        pass  # legacy bare-hash marker
    if stored != expected:
        fail(
            "answers.conf differs from the first installation of this directory "
            "(config fingerprint mismatch). Hard keys may not change after install; "
            "new default keys are exempt via SOFT_MIGRATION_KEYS.")


def save_marker(root, cfg):
    marker = root / ".installer-config-sha256"
    write(marker, json.dumps({"v": 2, "fingerprint": fingerprint(cfg)}) + "\n")
    release = root / ".installer-release"
    if not release.is_file():
        write(release, "v2\n")

# --------------------------------------------------------------------------
# TLS normalization (PEM/DER/mixed input -> ordered chain + key)
# --------------------------------------------------------------------------
def tls_cmd(args, data):
    r = subprocess.run(["openssl"] + args, input=data, capture_output=True, timeout=30)
    if r.returncode:
        fail("TLS: OpenSSL rejected input for " + args[0])
    return r.stdout


def split_certs(raw):
    parts, pos = [], 0
    while pos < len(raw):
        if raw[pos:pos + 1] in (b" ", b"\r", b"\n", b"\t"):
            pos += 1
            continue
        if raw[pos:pos + 3] == b"\xef\xbb\xbf":
            pos += 3
            continue
        if raw.startswith(b"-----BEGIN CERTIFICATE-----", pos):
            end = raw.find(b"-----END CERTIFICATE-----", pos)
            if end < 0:
                fail("TLS: incomplete PEM certificate")
            end += len(b"-----END CERTIFICATE-----")
            fmt = "PEM"
        else:
            if raw[pos:pos + 1] != b"\x30" or pos + 2 > len(raw):
                fail("TLS: unknown bytes at offset " + str(pos))
            size, header = raw[pos + 1], 2
            if size & 128:
                n = size & 127
                if not 1 <= n <= 4 or pos + 2 + n > len(raw):
                    fail("TLS: invalid DER length")
                size = int.from_bytes(raw[pos + 2:pos + 2 + n], "big")
                header += n
            end = pos + header + size
            if end > len(raw):
                fail("TLS: truncated DER")
            fmt = "DER"
        parts.append(tls_cmd(["x509", "-inform", fmt, "-outform", "PEM"], raw[pos:end]))
        pos = end
    if not parts:
        fail("TLS: no certificates")
    return parts


def normalize_tls(certs, domain):
    chain = split_certs(certs["TLS_CERT_FILE"].read_bytes())
    ca = split_certs(certs["CA_CERT_FILE"].read_bytes())
    raw = certs["TLS_KEY_FILE"].read_bytes()
    fmt = "PEM" if b"-----BEGIN " in raw else "DER"
    key = tls_cmd(["pkey", "-inform", fmt, "-outform", "PEM", "-passin", "pass:"], raw)
    pub = tls_cmd(["pkey", "-pubout"], key)
    matches = [i for i, c in enumerate(chain) if tls_cmd(["x509", "-pubkey", "-noout"], c) == pub]
    if len(matches) != 1:
        fail("TLS: unique leaf matching private key not found")
    leaf = chain.pop(matches[0])
    ordered = [leaf]
    while chain:
        issuer = tls_cmd(["x509", "-noout", "-issuer", "-nameopt", "RFC2253"], ordered[-1]).split(b"=", 1)[1].strip()
        idx = [i for i, c in enumerate(chain)
               if tls_cmd(["x509", "-noout", "-subject", "-nameopt", "RFC2253"], c).split(b"=", 1)[1].strip() == issuer]
        if len(idx) != 1:
            fail("TLS: ambiguous or unrelated certificates in chain")
        ordered.append(chain.pop(idx[0]))
    result = {"TLS_CERT_FILE": b"".join(ordered), "CA_CERT_FILE": b"".join(ca), "TLS_KEY_FILE": key}
    with tempfile.TemporaryDirectory(prefix="element-tls-check.") as d:
        d = Path(d)
        for k, v in result.items():
            (d / k).write_bytes(v)
            (d / k).chmod(0o600)
        (d / "leaf.pem").write_bytes(leaf)
        run(["openssl", "x509", "-in", str(d / "leaf.pem"), "-noout", "-checkend", "86400"])
        run(["openssl", "verify", "-CAfile", str(d / "CA_CERT_FILE"), "-untrusted", str(d / "TLS_CERT_FILE"),
             "-verify_hostname", domain, "-purpose", "sslserver", str(d / "leaf.pem")])
    print("OK: TLS normalized; chain, domain, expiry and private key verified.", flush=True)
    return result

# --------------------------------------------------------------------------
# pre-flight validation shared by --check and --install
# --------------------------------------------------------------------------
MIN_FREE_DISK_BYTES = 5 * 1024 ** 3


def check_disk_space(path, min_free=MIN_FREE_DISK_BYTES):
    """Refuse to start when the target filesystem is nearly full.

    --install writes images, database and recording data into INSTALL_DIR;
    a full disk mid-build leaves a half-initialized stack. The check runs
    for --check and --install alike, before any Docker build is attempted.
    """
    target = Path(path)
    while not target.exists() and target != target.parent:
        target = target.parent          # INSTALL_DIR is created later; the
    free = shutil.disk_usage(target).free  # parent sits on the same volume
    if free < min_free:
        fail(
            "Not enough disk space on %s: %.1f GiB free, %.1f GiB required "
            "before starting Docker builds. Free at least %.1f GiB on the "
            "filesystem of %s." % (target, free / 2 ** 30, min_free / 2 ** 30,
                                   min_free / 2 ** 30, path))
    print("OK: disk space on %s: %.1f GiB free (minimum %.1f GiB)"
          % (target, free / 2 ** 30, min_free / 2 ** 30), flush=True)


def compose_project_ports(root):
    """Host ports bound by containers of the compose project in `root`.

    An update run re-runs the port check while the old stack is still up, so
    ports already bound by this INSTALL_DIR's own containers are not blockers.
    Docker compose labels every container with the project working_dir.
    """
    ports = set()
    try:
        data = output(["docker", "ps",
                       "--filter", "label=com.docker.compose.project.working_dir="
                       + str(root),
                       "--format", "{{.Ports}}"])
    except (subprocess.CalledProcessError, OSError):
        return ports
    for match in re.finditer(r":(\d+)->", data):
        ports.add(int(match.group(1)))
    return ports


def check_ports_free(root, wanted):
    """Fail when a required port is taken by something other than this
    INSTALL_DIR's own compose project."""
    own_ports = compose_project_ports(root)
    for port in wanted:
        if port in own_ports:
            continue
        with socket.socket() as s:
            try:
                s.bind(("0.0.0.0", port))
            except OSError:
                fail("TCP port is busy: " + str(port))


def resolve_cert_paths(a, answers_path):
    certs = {}
    for key in ("TLS_CERT_FILE", "TLS_KEY_FILE", "CA_CERT_FILE"):
        p = Path(a.raw(key))
        if not p.is_absolute():
            p = answers_path.parent / p
        p = p.resolve()
        if not p.is_file():
            fail("Missing local file " + key + ": " + str(p))
        certs[key] = p
    return certs


def validate_common(a, answers_path, check_ports=True):
    """All checks that need no changes; raises/fails on blockers."""
    if os.geteuid() != 0:
        fail("Run as root.")
    domain = a.raw("DOMAIN")
    if not re.fullmatch(r"[a-zA-Z0-9.-]+", domain):
        fail("DOMAIN must be a DNS name without scheme and path.")
    if a.raw("SYNAPSE_SERVER_NAME") and a.raw("SYNAPSE_SERVER_NAME") != domain:
        fail("SYNAPSE_SERVER_NAME must match DOMAIN in v0.x.")
    for key in ("ADMIN_USER", "RECORDER_USER"):
        if not re.fullmatch(r"[a-z0-9._=-]+", a.raw(key)):
            fail(key + ": set the local part of the Matrix ID, without @ and domain.")
    if a.raw("ADMIN_USER") == a.raw("RECORDER_USER"):
        fail("Admin and recorder must be different users.")

    import ipaddress
    address = ipaddress.IPv4Address(a.raw("SERVER_IP"))
    if address.is_loopback or address.is_unspecified or address.is_multicast:
        fail("SERVER_IP must be the new server LAN address")
    if not shutil.which("ip"):
        fail("Install iproute2 first")
    interfaces = json.loads(output(["ip", "-j", "-4", "address", "show"]))
    local_ips = {ai.get("local") for iface in interfaces for ai in iface.get("addr_info", [])}
    if a.raw("SERVER_IP") not in local_ips:
        fail("SERVER_IP=" + a.raw("SERVER_IP") + " is not assigned to this server. Local IPs: "
             + ", ".join(sorted(local_ips)))
    print("OK: media IP belongs to this server:", a.raw("SERVER_IP"), flush=True)

    worker_count = a.i("RECORDING_WORKERS", 4)
    if worker_count not in (2, 4):
        fail("RECORDING_WORKERS must be 2 or 4")

    ports = {
        "rec": a.i("RECORDER_API_PORT", 8788),
        "ec": a.i("SOCAT_PORT", 8090),
        "pub": a.i("RECORDINGS_WEB_PORT", 8899),
        "syn": a.i("SYNAPSE_LOCAL_PORT", 18008),
        "lk": a.i("LIVEKIT_LOCAL_PORT", 17880),
    }
    fixed_tcp = [80, 443, 8448, 5350, 7881]
    all_tcp = fixed_tcp + list(ports.values())
    if len(set(all_tcp)) != len(all_tcp) or any(p < 1 or p > 65535 for p in all_tcp):
        fail("Duplicate or invalid TCP port value.")

    root = Path(a.raw("INSTALL_DIR")).resolve()
    if root == Path("/") or not str(root).startswith("/opt/"):
        fail("INSTALL_DIR must be a dedicated directory inside /opt.")
    if not shutil.which("openssl"):
        fail("openssl is required: apt-get update && apt-get install -y openssl")
    check_disk_space(root)

    certs = resolve_cert_paths(a, answers_path)
    validate_images(a)
    if check_ports:
        check_ports_free(root, all_tcp)
    return root, certs, domain, worker_count, ports, baseurl(domain)


def baseurl(domain):
    return "https://" + domain

# --------------------------------------------------------------------------
# secrets: 0600 files only, never compose env, never argv
# --------------------------------------------------------------------------
def write_secret(path, value):
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(value + "\n")


def prepare_secrets(root, a, worker_count, domain):
    """Secrets -> config/secrets/* (0600): bot passwords, service tokens and
    the PostgreSQL password. Returns (bot_accounts, internal_secrets).
    POSTGRES_PASSWORD is resolved here and stored back into the answers
    object so homeserver.yaml always matches the secret file:
    answers value -> existing file -> freshly generated."""
    secrets_dir = root / "config" / "secrets"
    secrets_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(secrets_dir, 0o700)

    passwords = []
    try:
        passwords = a.passwords()
    except answers_mod.AnswersError as exc:
        print("NOTE: %s" % exc, flush=True)

    first_local = a.raw("RECORDER_USER")
    bot_accounts = [{"user": first_local}]
    for i in range(2, worker_count + 1):
        bot_accounts.append({"user": "recpool_" + secrets.token_hex(8)})

    generated = False
    for i in range(1, worker_count + 1):
        target = secrets_dir / ("bot-%d.password" % i)
        if target.is_file():
            continue
        value = passwords[i - 1] if i <= len(passwords) else (passwords[0] if passwords else "")
        if not value:
            value = secrets.token_urlsafe(24)
            generated = True
        write_secret(target, value)

    # Save the generated admin and recorder passwords into 0600 secret files
    # (they used to be printed nowhere and saved nowhere, so after --install
    # nobody could log in as admin or as the recorder bot). The answers object
    # is resolved exactly like POSTGRES_PASSWORD, so register_users()
    # registers these values and nothing else.
    admin_file = secrets_dir / "admin.password"
    provided_admin = a.raw("ADMIN_PASSWORD")
    stored_admin = admin_file.read_text(encoding="utf-8").strip() \
        if admin_file.is_file() else ""
    if stored_admin:
        if provided_admin and provided_admin != stored_admin:
            print("NOTE: ADMIN_PASSWORD from answers differs from %s; keeping "
                  "the file value. Delete the file before a fresh install to "
                  "switch." % admin_file, flush=True)
    else:
        stored_admin = provided_admin or secrets.token_urlsafe(24)
        write_secret(admin_file, stored_admin)
    a["ADMIN_PASSWORD"] = stored_admin

    # The recorder bot account (RECORDER_USER) is bot-1 of the pool; expose
    # its password under a stable name too. bot-1.password always exists
    # after the loop above.
    write_secret(secrets_dir / "recorder.password",
                 (secrets_dir / "bot-1.password").read_text(
                     encoding="utf-8").strip())

    secret_path = root / "config" / "generated-secrets.json"
    if secret_path.exists():
        internal = json.loads(secret_path.read_text())
    else:
        internal = {k: secrets.token_hex(32) for k in
                    ("registration", "macaroon", "form", "recorder_api")}
        jwrite(secret_path, internal)
    write_secret(secrets_dir / "recorder-api.token", internal["recorder_api"])
    portal = secrets_dir / "portal.secret"
    if not portal.exists():
        write_secret(portal, secrets.token_hex(32))

    # LiveKit API credentials. A live --install crashed jwt/livekit with
    #   'LIVEKIT_KEY* / LIVEKIT_SECRET* and LIVEKIT_URL must be set'
    #   '{"apiKey": ""}'
    # because the empty answers values travelled straight into compose.json
    # and livekit.yaml. Generate strong values on first install, keep them
    # in generated-secrets.json (they survive an update run) and let an
    # explicit answers pair win over generation.
    provided_key = a.raw("LIVEKIT_KEY")
    provided_secret = a.raw("LIVEKIT_SECRET")
    if provided_key and provided_secret:
        a["LIVEKIT_KEY"] = provided_key
        a["LIVEKIT_SECRET"] = provided_secret
    elif provided_key or provided_secret:
        fail("LIVEKIT_KEY and LIVEKIT_SECRET must be set together, or both "
             "left empty for generation.")
    else:
        internal.setdefault("livekit_key", secrets.token_hex(16))    # 32 chars
        internal.setdefault("livekit_secret", secrets.token_urlsafe(32))
        jwrite(secret_path, internal)
        a["LIVEKIT_KEY"] = internal["livekit_key"]
        a["LIVEKIT_SECRET"] = internal["livekit_secret"]

    # PostgreSQL password: never in compose env. It lives in this 0600 file,
    # mounted into the postgres container as POSTGRES_PASSWORD_FILE; Synapse
    # reads the same value from homeserver.yaml (also 0600). An empty
    # POSTGRES_PASSWORD means "generate" (answers.py schema) - the old code
    # passed the empty string straight into compose.json and the postgres
    # entrypoint refused to initialize ("superuser password is not specified").
    # The file wins over a later changed answers value: the database volume is
    # already initialized with the file password, so switching would lock
    # Synapse out. Delete the file to adopt a new password on a fresh volume.
    pg_file = secrets_dir / "postgres.password"
    provided = a.raw("POSTGRES_PASSWORD")
    stored = pg_file.read_text(encoding="utf-8").strip() if pg_file.is_file() else ""
    if stored:
        if provided and provided != stored:
            print("NOTE: POSTGRES_PASSWORD from answers differs from %s; keeping the "
                  "file value (the database is initialized with it). Delete the file "
                  "before a fresh install to switch." % pg_file, flush=True)
    else:
        stored = provided or secrets.token_urlsafe(24)
        write_secret(pg_file, stored)
    a["POSTGRES_PASSWORD"] = stored

    if generated:
        print("OK: generated bot passwords were written into %s (mode 0600)" % secrets_dir, flush=True)
    return bot_accounts, internal


def stage_element_module(root, a):
    """Stage the Element Web module (official Module API) under /modules.

    The stock Element Web image loads every directory under /modules and the
    entrypoint appends the "modules" entry to config.json itself. No HTML is
    patched anywhere.
    """
    modules_root = root / "element-modules"
    staging = root / "element-modules.staging"
    shutil.rmtree(staging, ignore_errors=True)
    dest = staging / "recorder"
    (dest / "locales").mkdir(parents=True, exist_ok=True)
    files = {
        "element-module/index.js": dest / "index.js",
        "element-module/manifest.json": dest / "manifest.json",
        "element-module/package.json": dest / "package.json",
        "element-module/locales/ru.json": dest / "locales" / "ru.json",
        "element-module/locales/en.json": dest / "locales" / "en.json",
    }
    for rel, target in files.items():
        if (SOURCE_ROOT / rel).is_file():
            shutil.copyfile(SOURCE_ROOT / rel, target)
            target.chmod(0o644)
    if not (dest / "index.js").is_file():
        fail("element-module/index.js is missing from the package")
    if modules_root.is_dir():
        trash = root / "element-modules.old"
        shutil.rmtree(trash, ignore_errors=True)
        os.rename(modules_root, trash)
        os.rename(staging, modules_root)
        shutil.rmtree(trash, ignore_errors=True)
    else:
        os.rename(staging, modules_root)
    os.chmod(modules_root, 0o755)

    # chmod directories and files inside element-modules as required:
    for root_dir, dirs, files in os.walk(modules_root):
        for d in dirs:
            os.chmod(os.path.join(root_dir, d), 0o755)
        for f in files:
            os.chmod(os.path.join(root_dir, f), 0o644)

    print("OK: Element module staged at", modules_root, flush=True)

# --------------------------------------------------------------------------
# configuration files
# --------------------------------------------------------------------------
def build_traefik(domain):
    static = {
        "entryPoints": {
            "web": {"address": ":80", "http": {"redirections": {
                "entryPoint": {"to": "secure", "scheme": "https"}}}},
            "secure": {"address": ":443", "transport": {
                "respondingTimeouts": {"readTimeout": "300s", "writeTimeout": "0s"}}},
            "federation": {"address": ":8448"},
            "turn": {"address": ":5350"},
        },
        "providers": {"file": {"filename": "/config/dynamic.yml", "watch": True}},
        "log": {"level": "INFO"},
        "accessLog": {},
        "api": {"dashboard": False},
    }
    routers, services, middlewares = {}, {}, {}

    def route(name, rule, host, port, priority, strip=None):
        services[name] = {"loadBalancer": {
            "servers": [{"url": "http://" + host + ":" + str(port)}]}}
        router = {
            "rule": "Host(`" + domain + "`) && (" + rule + ")",
            "entryPoints": ["secure"], "tls": {},
            "service": name, "priority": priority,
        }
        if strip:
            middlewares[name + "-strip"] = {"stripPrefix": {"prefixes": [strip]}}
            router["middlewares"] = [name + "-strip"]
        routers[name] = router

    route("element", "PathPrefix(`/`)", "element", 8080, 1)
    route("synapse", "PathPrefix(`/_matrix`) || PathPrefix(`/_synapse`)",
          "synapse", 8008, 100)
    route("call", "PathPrefix(`/call`)", "call", 8080, 50, "/call")
    route("jwt", "PathPrefix(`/livekit-jwt-service`)", "jwt", 8080, 50,
          "/livekit-jwt-service")
    route("livekit", "PathPrefix(`/livekit-server`)", "livekit", 7880, 50,
          "/livekit-server")
    route("controller", "PathPrefix(`/recording/`) || Path(`/recording`)",
          "controller", 8765, 50, "/recording")
    route("recordings", "PathPrefix(`/recordings`)", "recordings", 80, 100,
          "/recordings")
    route("admin", "PathPrefix(`/synapse-admin`)", "admin", 8080, 100,
          "/synapse-admin")
    route("wellknown", "PathPrefix(`/.well-known/matrix/`)", "wellknown", 80, 100)
    middlewares["trailing"] = {"redirectRegex": {
        "regex": r"^(https?://[^/]+/(?:recordings|synapse-admin|call))$",
        "replacement": "${1}/", "permanent": True}}
    for name in ("recordings", "admin", "call"):
        routers[name]["middlewares"].insert(0, "trailing")
    routers["federation"] = {
        "rule": "Host(`" + domain + "`) && PathPrefix(`/_matrix`)",
        "entryPoints": ["federation"], "tls": {}, "service": "synapse",
    }
    dynamic = {
        "http": {"routers": routers, "services": services, "middlewares": middlewares},
        "tcp": {
            "routers": {"turn": {
                "rule": "HostSNI(`" + domain + "`)", "entryPoints": ["turn"],
                "tls": {}, "service": "turn"}},
            "services": {"turn": {"loadBalancer": {
                "servers": [{"address": "livekit:5350"}]}}},
        },
        "tls": {
            "certificates": [{"certFile": "/certs/fullchain.pem",
                              "keyFile": "/certs/privkey.pem"}],
            "stores": {"default": {"defaultCertificate": {
                "certFile": "/certs/fullchain.pem", "keyFile": "/certs/privkey.pem"}}},
        },
    }
    return static, dynamic


def build_element_config(domain, a):
    """Element Web config.json with the official module entry. The HTML of
    Element Web is never patched."""
    url = baseurl(domain)
    cfg = {
        "brand": "Element",
        "default_server_config": {
            "m.homeserver": {"base_url": url, "server_name": domain}
        },
        "disable_custom_urls": True, "disable_guests": True,
        "default_theme": "light", "show_labs_settings": True,
        "element_call": {"url": url + "/call", "use_exclusively": True,
                         "participant_limit": 8, "brand": "Element Call"},
        "features": {"feature_element_call_video_rooms": True,
                     "feature_group_calls": True, "feature_video_rooms": True},
        # Official Element Web Module API: the recording button is an ESM
        # module loaded from /modules (mounted read-only from the host).
        "modules": ["/" + MODULES_REL],
        MODULE_KEY: {
            "apiBase": "/recording",
            "recordingsPath": "/recordings/",
            "lang": a.raw("INSTALL_LANGUAGE", "ru"),
            "showRecordingsLink": True,
            "alwaysVisible": True,
            "pollIntervalMs": 5000,
            "statusTimeoutMs": 12000,
            "actionTimeoutMs": 90000,
        },
    }
    return cfg

# --------------------------------------------------------------------------
# deployment tree + compose.json
# --------------------------------------------------------------------------
SOURCE_FILES = [
    "src/recorder/server.js",
    "src/recorder/p63-observer.js",
    "src/recorder/entrypoint.sh",
    "src/recorder/pool-loopback-supervisor.py",
    "src/recorder/package.json",
    "src/recorder/package-lock.json",
    "src/recorder/Dockerfile",
    "src/controller/app.py",
    "src/controller/Dockerfile",
    "src/pool/pool-router.py",
    "src/pool/Dockerfile",
    "src/recordings-auth/app.py",
    "src/recordings-auth/Dockerfile",
    "src/portal/recordings_page.py",
    "locales/ru.json",
]


def stage_sources(root):
    for rel in SOURCE_FILES:
        if (SOURCE_ROOT / rel).is_file():
            copy_source(rel, root)


# A Dockerfile instruction that pulls the site CA into the image, e.g.
#     COPY ca.crt /usr/local/share/ca-certificates/site-ca.crt
# or the exec form: COPY ["ca.crt", "/usr/local/share/ca-certificates/..."].
CA_CONTEXT_RE = re.compile(
    r'(?im)^\s*COPY\s+(?:--[^\s]+\s+)*\[?\s*(?:"ca\.crt"|ca\.crt)\b')


def dockerfiles_requiring_ca(context_root):
    """Names of the build contexts (src/<name>) whose Dockerfile copies ca.crt."""
    names = []
    for dockerfile in sorted(Path(context_root).glob("*/Dockerfile")):
        text = dockerfile.read_text(encoding="utf-8", errors="replace")
        if CA_CONTEXT_RE.search(text):
            names.append(dockerfile.parent.name)
    return names


def stage_ca_certs(root, prepared_tls):
    """Stage the normalized CA as ca.crt into every build context that needs it.

    Live `--install` failed during `docker compose build rec-worker-1` with
        COPY ca.crt /usr/local/share/ca-certificates/site-ca.crt
        -> '"/ca.crt": not found'
    because the recorder build context never received the CA certificate.
    Any Dockerfile executing `COPY ca.crt ...` must find ca.crt next to it.
    """
    ca_bytes = prepared_tls["CA_CERT_FILE"]
    for name in dockerfiles_requiring_ca(root / "src"):
        dest = root / "src" / name / "ca.crt"
        dest.write_bytes(ca_bytes)
        dest.chmod(0o644)


def compose_escape(value):
    # Escape dollar signs for Compose interpolation; original values stay literal.
    if isinstance(value, str):
        return value.replace("$", "$$")
    if isinstance(value, list):
        return [compose_escape(x) for x in value]
    if isinstance(value, dict):
        return {k: compose_escape(v) for k, v in value.items()}
    return value

def build_compose(root, a, domain, worker_count, ports, bot_accounts, internal):
    url = baseurl(domain)

    def vol(src, dst, ro=False):
        return str(root / src) + ":" + dst + (":ro" if ro else "")

    def service(image, **extra):
        return dict(image=image, restart="unless-stopped",
                    logging={"driver": "json-file",
                             "options": {"max-size": "10m", "max-file": "3"}},
                    **extra)

    rec_image = "local/element-e2ee-recorder:v02"
    ctrl_image = "local/element-recording-controller:v02"
    s = {}

    s["postgres"] = service(a.raw("POSTGRES_IMAGE"),
        # Pinned container name: the companion scripts (addons/nextcloud-authentik)
        # address this PostgreSQL instance directly, independent of INSTALL_DIR
        # (a compose project prefix would otherwise rename the container).
        container_name="element-postgres-1",
        environment={"POSTGRES_USER": a.raw("POSTGRES_USER"),
                     # The password travels through a 0600 secret file,
                     # never env: an empty POSTGRES_PASSWORD env made the
                     # postgres entrypoint refuse to initialize the cluster.
                     "POSTGRES_PASSWORD_FILE": "/run/secrets/postgres.password",
                     "POSTGRES_DB": a.raw("POSTGRES_DB"),
                     "POSTGRES_INITDB_ARGS": "--encoding=UTF8 --locale=C",
                     "PGDATA": "/var/lib/postgresql/data"},
        volumes=[vol("data/postgres", "/var/lib/postgresql"),
                 vol("config/secrets", "/run/secrets", True)])

    s["synapse"] = service(a.raw("SYNAPSE_IMAGE"),
        # Pinned container name: the companion bootstrap-matrix-admin.sh
        # script and maintenance tooling address Synapse by this stable name.
        container_name="element-synapse-1",
        environment={"SYNAPSE_SERVER_NAME": domain,
                     "SYNAPSE_REPORT_STATS": "no", "UID": "991", "GID": "991"},
        volumes=[vol("data/synapse", "/data")],
        ports=[f"127.0.0.1:{ports['syn']}:8008"])

    # Element Web: config.json carries the official module entry; the module
    # itself is bind-mounted read-only at /modules. No HTML is patched.
    s["element"] = service(a.raw("ELEMENT_WEB_IMAGE"),
        environment={"ELEMENT_WEB_PORT": "8080"},
        volumes=[vol("config/element.json", "/app/config.json"),
                 vol("element-modules", "/modules", True)])

    s["call"] = service(a.raw("ELEMENT_CALL_IMAGE"),
        volumes=[vol("config/call.json", "/app/config.json", True)],
        ports=[f"127.0.0.1:{ports['ec']}:8080"])

    s["livekit"] = service(a.raw("LIVEKIT_IMAGE"),
        command=["--config", "/config.yaml"],
        volumes=[vol("config/livekit.yaml", "/config.yaml", True)],
        ports=[f"127.0.0.1:{ports['lk']}:7880", "7881:7881",
               "7882:7882/udp", "3479:3479/udp", "30000-30020:30000-30020/udp"])

    # Guard: an empty LIVEKIT_KEY made lk-jwt-service sign tokens with
    # '{"apiKey": ""}' and LiveKit reject its own config. prepare_secrets()
    # always resolves non-empty values; fail loudly instead of deploying a
    # broken pair where jwt and livekit.yaml disagree.
    livekit_key, livekit_secret = a.raw("LIVEKIT_KEY"), a.raw("LIVEKIT_SECRET")
    livekit_url = "wss://" + domain + "/livekit-server"
    if not livekit_key or not livekit_secret or not livekit_url:
        fail("LIVEKIT_KEY, LIVEKIT_SECRET and LIVEKIT_URL must be non-empty "
             "for the jwt service and livekit.yaml.")
    s["jwt"] = service(a.raw("JWT_IMAGE"),
        environment={
            "LIVEKIT_URL": livekit_url,
            "LIVEKIT_KEY": livekit_key,
            "LIVEKIT_SECRET": livekit_secret,
            "LIVEKIT_FULL_ACCESS_HOMESERVERS": domain,
            "LIVEKIT_CS_API_URL_OVERRIDES": domain + "=http://synapse:8008",
            "SSL_CERT_FILE": "/site-ca.crt",
        },
        volumes=[vol("certs/ca.crt", "/site-ca.crt", True)],
        extra_hosts=[domain + ":host-gateway"])

    worker_urls = ",".join("http://rec-worker-%d:8788" % i for i in range(1, worker_count + 1))

    s["recorder"] = service("local/element-recorder-pool:v02",
        build={"context": str(root / "src/pool")},
        environment={"RECORDER_API_TOKEN": internal["recorder_api"],
                     "SYNAPSE_URL": "http://synapse:8008",
                     "POOL_WORKERS": json.dumps([
                         {"name": "rec-worker-%d" % i,
                          "url": "http://rec-worker-%d:8788" % i,
                          "user_id": "@" + bot_accounts[i - 1]["user"] + ":" + domain}
                         for i in range(1, worker_count + 1)])})

    for i, account in enumerate(bot_accounts, 1):
        worker_env = {
            "EC_URL": "http://127.0.0.1:8090",
            "SYNAPSE_URL": "http://synapse:8008",
            "MATRIX_HS": url,
            "LK_INTERNAL": "livekit:7880",
            "REC_USER": account["user"],
            # The password travels through a 0600 secret file, never env.
            # REC_PASS_FILE is the name p63-observer.js reads first; the
            # legacy RECORDER_PASSWORD_FILE alias stays supported by
            # server.js for pre-existing deployments.
            "REC_PASS_FILE": "/run/secrets/bot-%d.password" % i,
            "REC_DEVICE_ID": "RECPOOL%03d" % i,
            "WORKER_INDEX": str(i),
            "RECORDER_API_TOKEN": internal["recorder_api"],
            "PORT": "8788", "BIND": "0.0.0.0",
            "W_GATE": "15000", "W_ROOM": "5000",
            "RECORD_SECS": "7200", "WAIT_VID": "120",
            "REQUIRE_REMOTE": "0",
            "NODE_EXTRA_CA_CERTS": "/usr/local/share/ca-certificates/site-ca.crt",
        }
        s["rec-worker-%d" % i] = service(rec_image,
            build={"context": str(root / "src/recorder")},
            entrypoint=["/usr/bin/tini", "--", "python3", "/app/pool-loopback-supervisor.py"],
            shm_size="1gb", environment=worker_env,
            extra_hosts=[domain + ":host-gateway"],
            volumes=[vol("out", "/out"), vol("public", "/public"),
                     vol("config/secrets", "/run/secrets", True),
                     vol("data/profile-worker-%d" % i, "/work/profile-spk")],
            stop_grace_period="120s")

    s["controller"] = service(ctrl_image,
        build={"context": str(root / "src/controller")},
        environment={
            "SYNAPSE_URL": "http://synapse:8008",
            "SYNAPSE_FEDERATION_URL": "http://synapse:8008",
            "RECORDER_URLS": worker_urls,
            "RECORDER_ACCOUNTS": ",".join("@" + acc["user"] + ":" + domain for acc in bot_accounts),
            "RECORDER_TOKEN_FILE": "/run/secrets/recorder-api.token",
            "OPENID_VERIFY": a.raw("OPENID_VERIFY", "on"),
            "DOMAIN": domain,
            "INSTALL_LANGUAGE": a.raw("INSTALL_LANGUAGE", "ru"),
            "OUTPUT_DIR": "/out",
            "STATE_FILE": "/data/state.json",
            "TLS_CA_FILE": "/certs/ca.crt",
            "RECORDING_MIN_POWER_LEVEL": a.raw("RECORDING_MIN_POWER_LEVEL", "50"),
        },
        volumes=[vol("data/controller", "/data"), vol("public", "/out"),
                 vol("config/secrets", "/run/secrets", True),
                 vol("certs", "/certs", True)])

    s["publisher"] = service("local/element-recorder-publisher:v02",
        build={"context": str(root / "src/publisher")},
        environment={
            "OUTPUT_DIR": "/out",
            "PUBLIC_DIR": "/public",
            "DOMAIN": domain,
            "INSTALL_LANGUAGE": a.raw("INSTALL_LANGUAGE", "ru"),
            "RECORDINGS_LOCALE_DIR": "/app/locales",
        },
        volumes=[vol("out", "/out", True), vol("public", "/public")])

    # Zero-copy Nextcloud export: bind-mount the Nextcloud recordings directory
    # into the publisher so it can write .part -> .mp4 atomically straight
    # into the host tree that Nextcloud itself serves (no WebDAV/HTTP upload).
    if a.b("NEXTCLOUD_EXPORT_ENABLED"):
        nc_path = str(Path(a.s("NEXTCLOUD_RECORDINGS_PATH")).resolve())
        s["publisher"]["environment"].update({
            "NEXTCLOUD_EXPORT_ENABLED": "true",
            "NEXTCLOUD_RECORDINGS_PATH": nc_path,
            "NEXTCLOUD_UID": a.s("NEXTCLOUD_UID", "33"),
            "NEXTCLOUD_GID": a.s("NEXTCLOUD_GID", "33"),
        })
        s["publisher"]["volumes"].append(f"{nc_path}:{nc_path}")

    s["recordings"] = service("element-recordings",
        build={"context": str(root / "src/recordings-auth")},
        environment={
            "PUBLIC_DIR": "/public",
            "SYNAPSE_URL": "http://synapse:8008",
            "SYNAPSE_FEDERATION_URL": "http://synapse:8008",
            "DOMAIN": domain,
            "INSTALL_LANGUAGE": a.raw("INSTALL_LANGUAGE", "ru"),
            "RECORDINGS_MIN_POWER_LEVEL": a.raw("RECORDING_MIN_POWER_LEVEL", "50"),
            "RECORDER_ACCOUNTS": ",".join("@" + acc["user"] + ":" + domain for acc in bot_accounts),
            "RECORDER_BOT_PASSWORD_FILE": "/run/secrets/bot-1.password",
            "PORTAL_SECRET_FILE": "/run/secrets/portal.secret",
            "RECORDINGS_LOCALE_DIR": "/app/locales",
            "TLS_CA_FILE": "/certs/ca.crt",
        },
        ports=[f"127.0.0.1:{ports['pub']}:80"],
        volumes=[vol("public", "/public", True),
                 vol("config/secrets", "/run/secrets", True),
                 vol("certs", "/certs", True)])

    s["wellknown"] = service(a.raw("NGINX_IMAGE"),
        volumes=[vol("well-known", "/usr/share/nginx/html", True),
                 vol("config/static-nginx.conf", "/etc/nginx/conf.d/default.conf", True)])
    s["admin"] = service(a.raw("ADMIN_IMAGE"))
    s["traefik"] = service(a.raw("TRAEFIK_IMAGE"),
        # Pinned container name: the companion scripts and firewall helper
        # reference Traefik by this stable name.
        container_name="element-traefik-1",
        command=["--configFile=/config/traefik.json"],
        ports=["80:80", "443:443", "8448:8448", "5350:5350"],
        volumes=[vol("config", "/config", True), vol("certs", "/certs", True)])

    return {"name": "element", "services": compose_escape(s)}


# --------------------------------------------------------------------------
# install orchestration
# --------------------------------------------------------------------------
def turn_domain(domain, server_ip):
    """The TURN domain LiveKit accepts.

    LiveKit refuses a single-label hostname ('TURN domain is not correct'),
    which is exactly what happens when DOMAIN is a local name like `meet`.
    TLS for TURN terminates on Traefik (external_tls: true), so LiveKit only
    needs a value it can validate: a dotted name. The media IP of this
    server qualifies.
    """
    if "." in domain:
        return domain
    ip = str(server_ip or "").strip()
    return ip if "." in ip else domain


def write_configs(root, a, domain, worker_count, certs, prepared_tls):
    for directory in ("certs", "config", "data/postgres", "data/synapse",
                      "data/controller", "out", "public", "well-known/.well-known/matrix"):
        (root / directory).mkdir(parents=True, exist_ok=True)
    for public_path in (root / "public", root / "well-known",
                        root / "well-known/.well-known",
                        root / "well-known/.well-known/matrix"):
        public_path.mkdir(parents=True, exist_ok=True)
        public_path.chmod(0o755)
    for key, name in (("TLS_CERT_FILE", "fullchain.pem"),
                      ("TLS_KEY_FILE", "privkey.pem"),
                      ("CA_CERT_FILE", "ca.crt")):
        (root / "certs" / name).write_bytes(prepared_tls[key])
        (root / "certs" / name).chmod(0o600)

    url = baseurl(domain)
    jwrite(root / "config/element.json", build_element_config(domain, a), 0o644)
    jwrite(root / "config/call.json", {
        "default_server_config": {
            "m.homeserver": {"base_url": url, "server_name": domain}
        },
        "livekit": {"livekit_service_url": url + "/livekit-jwt-service"},
    }, 0o644)
    jwrite(root / "well-known/.well-known/matrix/client", {
        "m.homeserver": {"base_url": url},
        "org.matrix.msc4143.rtc_foci": [{
            "type": "livekit",
            "livekit_service_url": url + "/livekit-jwt-service",
        }],
    }, 0o644)
    jwrite(root / "well-known/.well-known/matrix/server",
           {"m.server": domain + ":8448"}, 0o644)
    jwrite(root / "config/livekit.yaml", {
        "port": 7880, "bind_addresses": ["0.0.0.0"],
        "keys": {a.raw("LIVEKIT_KEY"): a.raw("LIVEKIT_SECRET")},
        "room": {"auto_create": False},
        "rtc": {"tcp_port": 7881, "udp_port": 7882,
                "use_external_ip": False, "node_ip": a.raw("SERVER_IP")},
        "turn": {"enabled": True,
                 "domain": turn_domain(domain, a.raw("SERVER_IP")),
                 "external_tls": True,
                 "tls_port": 5350, "udp_port": 3479,
                 "relay_range_start": 30000, "relay_range_end": 30020},
        "logging": {"level": "info"},
    }, 0o644)
    write(root / "config/static-nginx.conf", """server {
 listen 80;
 root /usr/share/nginx/html;
 location / {
   default_type application/json;
   add_header Access-Control-Allow-Origin "*" always;
   try_files $uri =404;
 }
}
""", 0o644)
    static_traefik, dynamic = build_traefik(domain)
    jwrite(root / "config/traefik.json", static_traefik)
    jwrite(root / "config/dynamic.yml", dynamic, 0o644)

# --- PART3 ---


def write_synapse_config(root, a, domain, internal):
    synpath = root / "data/synapse"
    synpath.mkdir(parents=True, exist_ok=True)
    search_all = a.raw("USER_DIRECTORY_SEARCH_ALL_USERS", "false").lower() == "true"
    synconfig = {
        "server_name": domain, "public_baseurl": baseurl(domain) + "/",
        "report_stats": False, "enable_registration": False,
        # Optional privacy toggle; false by default (see README, Security model).
        "user_directory": {"enabled": True, "search_all_users": search_all,
                           "prefer_local_users": True},
        "registration_shared_secret": internal["registration"],
        "macaroon_secret_key": internal["macaroon"], "form_secret": internal["form"],
        "signing_key_path": "/data/" + domain + ".signing.key",
        "log_config": "/data/log.config",
        "media_store_path": "/data/media_store",
        "database": {"name": "psycopg2", "args": {
            "user": a.raw("POSTGRES_USER"), "password": a.raw("POSTGRES_PASSWORD"),
            "database": a.raw("POSTGRES_DB"), "host": "postgres", "port": 5432,
            "cp_min": 5, "cp_max": 10}},
        "listeners": [{"port": 8008, "bind_addresses": ["0.0.0.0"],
                       "type": "http", "tls": False, "x_forwarded": True,
                       "resources": [{"names": ["client", "federation", "openid"],
                                      "compress": False}]}],
        "max_upload_size": "50M", "max_event_delay_duration": "24h",
        "experimental_features": {"msc4143_enabled": True, "msc4222_enabled": True,
                                  "msc4354_enabled": True},
        "matrix_rtc": {"transports": [{
            "type": "livekit", "livekit_service_url": baseurl(domain) + "/livekit-jwt-service"}]},
        "rc_message": {"per_second": 5, "burst_count": 50},
        # Generous login/join limits: every recording start (p63-observer.js)
        # AND every stop (server.js hangup cleanup) performs a Matrix login
        # as @recorder/@recpool_*, and rapid test recordings hit Synapse's
        # default rc_login (per_second ~0.1, burst 3) -> HTTP 429
        # 'ERROR Login failed: 429', observer exit=1, stuck Stop button.
        "rc_login": {
            "address": {"per_second": 5, "burst_count": 30},
            "account": {"per_second": 5, "burst_count": 30},
            "failed_attempts": {"per_second": 1, "burst_count": 10},
        },
        "rc_joins": {
            "local": {"per_second": 5, "burst_count": 20},
            "remote": {"per_second": 1, "burst_count": 10},
        },
        "rc_delayed_event_mgmt": {"per_second": 1, "burst_count": 20},
    }
    jwrite(synpath / "homeserver.yaml", synconfig)
    jwrite(synpath / "log.config", {
        "version": 1, "disable_existing_loggers": False,
        "formatters": {"basic": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"}},
        "handlers": {"console": {"class": "logging.StreamHandler",
                                 "formatter": "basic", "stream": "ext://sys.stdout"}},
        "root": {"level": "INFO", "handlers": ["console"]},
    })
    for p in (synpath / "homeserver.yaml", synpath / "log.config"):
        os.chown(p, 991, 991)


def register_users(root, a, domain, bot_accounts, internal, ports, compose_file):
    dc = ["docker", "compose", "-f", str(compose_file)]
    # Ignore shell proxy environment for local bootstrap API calls.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    local = "http://127.0.0.1:" + str(ports["syn"])

    def api(path, data=None):
        body = None if data is None else json.dumps(data).encode()
        req = urllib.request.Request(local + path, data=body,
                                     headers={"Content-Type": "application/json"})
        with opener.open(req, timeout=15) as response:
            return json.load(response)

    secrets_dir = root / "config" / "secrets"
    users = [(a.raw("ADMIN_USER"), a.raw("ADMIN_PASSWORD"), True)] + [
        (acc["user"], (secrets_dir / ("bot-%d.password" % (i + 1))).read_text().strip(), False)
        for i, acc in enumerate(bot_accounts)]
    for user, password, admin in users:
        nonce = api("/_synapse/admin/v1/register")["nonce"]
        message = "\0".join([nonce, user, password, "admin" if admin else "notadmin"])
        mac = hmac.new(internal["registration"].encode(),
                       message.encode(), hashlib.sha1).hexdigest()
        try:
            api("/_synapse/admin/v1/register", {
                "nonce": nonce, "username": user, "password": password,
                "admin": admin, "mac": mac})
        except urllib.error.HTTPError as e:
            error = json.loads(e.read())
            if error.get("errcode") != "M_USER_IN_USE":
                fail("User creation " + user + ": " + str(error))
        # Confirm credentials; never print access tokens.
        login = api("/_matrix/client/v3/login", {
            "type": "m.login.password",
            "identifier": {"type": "m.id.user", "user": user},
            "password": password, "device_id": "INSTALL_CHECK"
        })
        token = login["access_token"]
        req = urllib.request.Request(local + "/_matrix/client/v3/logout", data=b"{}",
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + token})
        with opener.open(req, timeout=15):
            pass
        print("USER OK:", user, flush=True)


def wait_for(label, check, timeout=180):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if check():
                print("READY:", label, flush=True)
                return
        except Exception:
            pass
        time.sleep(2)
    fail("Readiness timeout: " + label +
         ". Logs: docker compose logs --tail=100")

# --- PART4 ---


def deploy(root, a, domain, worker_count, ports, certs, prepared_tls):
    """Full installation; returns the compose file path."""
    run(["apt-get", "update"], env=dict(os.environ, DEBIAN_FRONTEND="noninteractive"))
    packages = ["ca-certificates", "curl", "openssl"]
    if not shutil.which("docker"):
        packages += ["docker.io", "docker-compose-v2"]
    run(["apt-get", "install", "-y", "--no-install-recommends"] + packages,
        env=dict(os.environ, DEBIAN_FRONTEND="noninteractive"))
    if subprocess.run(["docker", "compose", "version"],
                      stdout=subprocess.DEVNULL,
                      stderr=subprocess.DEVNULL).returncode:
        fail("Docker Compose v2 is missing. Install a compatible Compose plugin.")
    run(["systemctl", "enable", "--now", "docker"])

    root.mkdir(parents=True, exist_ok=True)
    root.chmod(0o700)

    stage_sources(root)
    stage_element_module(root, a)

    # Copy local maintenance files into the install tree so they survive
    # updates: --verify/--doctor/--uninstall/--save-images/--import-secrets
    # then work from <INSTALL_DIR> alone, with no network fetch and no repo
    # checkout. Whole directories (installer/, locales/) are copied
    # recursively; copy_source() accepts the str root used on Windows hosts.
    # tools/ is deliberately NOT copied: it is not part of
    # installer/sources.json, so the SOURCE_ROOT of a network bootstrap has no
    # tools/ directory and copying it crashed the live Ubuntu --install with
    # 'Runtime file missing: tools'. copy_source() now also skips gracefully
    # when a source path is absent.
    copy_source("install.sh", root)
    copy_source("installer", root)
    copy_source("locales", root)
    copy_source("VERSION", root)
    copy_source("answers.example", root)

    bot_accounts, internal = prepare_secrets(root, a, worker_count, domain)
    write_configs(root, a, domain, worker_count, certs, prepared_tls)
    write_synapse_config(root, a, domain, internal)

    # Publisher build context: flat publish.py + page renderer + locales.
    (root / "src/publisher").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(SOURCE_ROOT / "src/publisher/publish.py", root / "src/publisher/publish.py")
    shutil.copyfile(SOURCE_ROOT / "src/publisher/Dockerfile", root / "src/publisher/Dockerfile")
    shutil.copyfile(SOURCE_ROOT / "src/portal/recordings_page.py",
                    root / "src/publisher/recordings_page.py")
    (root / "src/publisher/locales").mkdir(exist_ok=True)
    shutil.copyfile(SOURCE_ROOT / "locales/ru.json", root / "src/publisher/locales/ru.json")
    (root / "src/recordings-auth/locales").mkdir(exist_ok=True)
    shutil.copyfile(SOURCE_ROOT / "locales/ru.json",
                    root / "src/recordings-auth/locales/ru.json")
    # The recordings build context must carry recordings_page.py next to
    # app.py: app.py imports it, and the live recordings container died with
    # 'ModuleNotFoundError: No module named recordings_page' when the module
    # lived only in src/portal/ (outside the build context).
    shutil.copyfile(SOURCE_ROOT / "src/portal/recordings_page.py",
                    root / "src/recordings-auth/recordings_page.py")

    # Every build context whose Dockerfile executes `COPY ca.crt ...` needs
    # the normalized CA staged next to it, or `docker compose build` fails
    # with '"/ca.crt": not found' (seen live on rec-worker-1).
    stage_ca_certs(root, prepared_tls)

    compose = build_compose(root, a, domain, worker_count, ports, bot_accounts, internal)
    compose_file = root / "compose.json"
    jwrite(compose_file, compose)
    dc = ["docker", "compose", "-f", str(compose_file)]
    run(dc + ["config", "--quiet"])

    # Host-side Nextcloud recordings directory (zero-copy export target).
    if a.b("NEXTCLOUD_EXPORT_ENABLED"):
        docker_bin = shutil.which("docker")
        nc_path = Path(a.s("NEXTCLOUD_RECORDINGS_PATH")).resolve()
        nc_uid = int(a.s("NEXTCLOUD_UID", "33"))
        nc_gid = int(a.s("NEXTCLOUD_GID", "33"))
        nc_container = a.s("NEXTCLOUD_CONTAINER_NAME") or "nextcloud-app"
        nc_retention = int(a.i("NEXTCLOUD_RETENTION_DAYS", 90))

        # Create the host directory with ownership/permissions for the container.
        nc_path.mkdir(parents=True, exist_ok=True)
        try:
            os.chown(nc_path, nc_uid, nc_gid)
        except PermissionError:
            pass
        os.chmod(nc_path, 0o775)

        # Scan path unit: watch the Webinars folder for new recordings.
        scan_path_unit = f"""[Unit]
Description=Rescan Nextcloud webinar recordings after upload
After=docker.service
Requires=docker.service

[Path]
PathChanged={nc_path}
Unit=nextcloud-recordings-scan.service

[Install]
WantedBy=multi-user.target
"""
        write("/etc/systemd/system/nextcloud-recordings-scan.path",
              scan_path_unit, 0o644)

        # Service that runs occ files:scan inside the Nextcloud container.
        scan_service = f"""[Unit]
Description=Run occ files:scan on the Nextcloud container for Webinars
After=docker.service
Requires=docker.service

[Service]
Type=oneshot
ExecStart={docker_bin} exec -u www-data {nc_container} php occ files:scan --path="/recordings-publisher/files/Webinars"

[Install]
WantedBy=multi-user.target
"""
        write("/etc/systemd/system/nextcloud-recordings-scan.service",
              scan_service, 0o644)

        # Cleanup timer: delete files older than NEXTCLOUD_RETENTION_DAYS days.
        cleanup_service = f"""[Unit]
Description=Delete Nextcloud webinar recordings older than {nc_retention} days
After=docker.service
Requires=docker.service

[Service]
Type=oneshot
ExecStart=/bin/sh -c 'find {nc_path} -type f -mtime +{nc_retention} -print -delete && {docker_bin} exec -u www-data {nc_container} php occ files:scan --path="/recordings-publisher/files/Webinars"'
"""
        write("/etc/systemd/system/nextcloud-recordings-cleanup.service",
              cleanup_service, 0o644)

        cleanup_timer = f"""[Unit]
Description=Daily cleanup of Nextcloud webinar recordings older than {nc_retention} days

[Timer]
OnCalendar=daily
Persistent=true

[Install]
WantedBy=timers.target
"""
        write("/etc/systemd/system/nextcloud-recordings-cleanup.timer",
              cleanup_timer, 0o644)

        run(["systemctl", "daemon-reload"])
        run(["systemctl", "enable", "--now", "nextcloud-recordings-scan.path"])
        run(["systemctl", "enable", "--now", "nextcloud-recordings-cleanup.timer"])

    official = [name for name in compose["services"]
                if name not in ("recorder", "controller", "publisher", "recordings")
                and not name.startswith("rec-worker-")]
    run(dc + ["pull"] + official)

    # PostgreSQL data directory ownership.
    pg_uid = int(output(["docker", "run", "--rm", "--user", "0",
                         "--entrypoint", "sh", a.raw("POSTGRES_IMAGE"),
                         "-c", "id -u postgres"]))
    pg_gid = int(output(["docker", "run", "--rm", "--user", "0",
                         "--entrypoint", "sh", a.raw("POSTGRES_IMAGE"),
                         "-c", "id -g postgres"]))
    pg_dir = root / "data/postgres"
    os.chown(pg_dir, pg_uid, pg_gid)
    os.chmod(pg_dir, 0o700)

    run(dc + ["up", "-d", "postgres"])
    wait_for("PostgreSQL", lambda: subprocess.run(
        dc + ["exec", "-T", "postgres", "pg_isready",
              "-U", a.raw("POSTGRES_USER"), "-d", a.raw("POSTGRES_DB")],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0)

    synpath = root / "data/synapse"
    os.chown(synpath, 991, 991)
    if not (synpath / (domain + ".signing.key")).exists():
        run(dc + ["run", "--rm", "--no-deps", "synapse", "generate"])
    run(dc + ["up", "-d", "synapse"])

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    local = "http://127.0.0.1:" + str(ports["syn"])

    def api(path, data=None):
        body = None if data is None else json.dumps(data).encode()
        req = urllib.request.Request(local + path, data=body,
                                     headers={"Content-Type": "application/json"})
        with opener.open(req, timeout=15) as response:
            return json.load(response)

    wait_for("Synapse", lambda: bool(api("/_matrix/client/versions")))
    register_users(root, a, domain, bot_accounts, internal, ports, compose_file)

    run(dc + ["build", "controller", "recorder", "publisher", "recordings", "rec-worker-1"])
    run(dc + ["up", "-d"])

    # Docker restart policies supervise detached containers after boot.
    docker_bin = shutil.which("docker")
    unit = f"""[Unit]
Description=Element conference and recording stack
Requires=docker.service
After=docker.service network-online.target
Wants=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
WorkingDirectory={root}
ExecStart={docker_bin} compose -f {compose_file} up -d
ExecStop={docker_bin} compose -f {compose_file} stop -t 60
TimeoutStartSec=600
TimeoutStopSec=300

[Install]
WantedBy=multi-user.target
"""
    write("/etc/systemd/system/element-stack.service", unit, 0o644)
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", "--now", "element-stack.service"])

    # Readiness is probed the way users reach the stack: through the public
    # HTTPS router (https://<DOMAIN>/recording/api/health), pinned to
    # 127.0.0.1 with --resolve and verified against the site CA
    # (prepared_tls['CA_CERT_FILE'], staged at <INSTALL_DIR>/certs/ca.crt).
    # The old loopback probe had a 5s timeout and reported
    # 'Readiness timeout: Recorder API' while Traefik was still starting;
    # the probe window is now 90 seconds.
    wait_for("Recorder API",
             lambda: https_ok(root, domain, "/recording/api/health", 15), 90)
    for i in range(1, worker_count + 1):
        run(dc + ["exec", "-T", "rec-worker-%d" % i, "pactl",
                  "--server=unix:/tmp/pulse/native", "list", "sinks", "short"])
    print("PARALLEL WORKERS READY:", worker_count)
    return compose_file

# --- PART5 ---


# --------------------------------------------------------------------------
# acceptance (--verify), diagnostics, teardown, images
# --------------------------------------------------------------------------
def https_ok(root, domain, path, timeout=10):
    cmd = [
        "curl", "--silent", "--show-error", "--fail", "--noproxy", "*",
        "--connect-timeout", "3", "--max-time", str(timeout),
        "--cacert", str(root / "certs/ca.crt"),
        "--resolve", f"{domain}:{443}:127.0.0.1",
        "-o", "/dev/null", baseurl(domain) + path]
    return subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def verify(root, a, domain, ports):
    """Acceptance: every point of the record button chain."""
    for path in ("/_matrix/client/versions", "/.well-known/matrix/client",
                 "/", "/call/", "/synapse-admin/", "/recordings/",
                 "/recording/api/health"):
        wait_for("HTTPS " + path, lambda p=path: https_ok(root, domain, p, 90), 90)

    # The Element module must actually be served by Element Web.
    module_rel = "element-modules/recorder/index.js"
    module_url = "/" + MODULES_REL
    module_bytes = (root / module_rel).read_bytes()
    served = subprocess.run([
        "curl", "--silent", "--show-error", "--fail", "--noproxy", "*",
        "--cacert", str(root / "certs/ca.crt"),
        "--resolve", domain + ":443:127.0.0.1",
        baseurl(domain) + module_url], capture_output=True)
    if served.returncode != 0 or served.stdout != module_bytes:
        fail("Element Web does not serve the recorder module byte-for-byte: " + module_url)
    print("VERIFIED: Element module served at", module_url, flush=True)
    print("VERIFY OK: module, API and recordings portal are reachable over HTTPS")


def doctor(answers_path):
    a = load_answers(answers_path)
    for key in sorted(a.redacted()):
        print("  %-36s %s" % (key, a.redacted()[key] or "-"))
    print("Doctor mode: read-only; detailed component checks run via --verify")

# --- PART6 ---


def uninstall(root, compose_file):
    if compose_file.is_file():
        subprocess.run(["docker", "compose", "-f", str(compose_file), "down", "--remove-orphans"],
                       check=False)
    subprocess.run(["systemctl", "disable", "--now", "element-stack.service"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    unit = Path("/etc/systemd/system/element-stack.service")
    if unit.exists():
        unit.unlink()
        subprocess.run(["systemctl", "daemon-reload"], check=False)
    print("Uninstalled containers and the systemd unit.")
    print("Kept: recordings, database, bot profiles:", root)


def save_images(root, target):
    compose_file = root / "compose.json"
    if not compose_file.is_file():
        fail("compose.json not found in " + str(root))
    compose = json.loads(compose_file.read_text())
    images = sorted({s["image"] for s in compose["services"].values() if s.get("image")})
    target.mkdir(parents=True, exist_ok=True)
    for ref in images:
        name = re.sub(r"[^A-Za-z0-9_.-]+", "_", ref) + ".tar"
        out = target / name
        print("Saving", ref, "->", out, flush=True)
        run(["docker", "save", "-o", str(out), ref])
    print("Images saved into", target)

# --- PART7 ---


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------
MODES = ("--check", "--install", "--verify", "--doctor", "--uninstall",
         "--save-images", "--sanitize", "--import-secrets", "--version")


def main(argv):
    if len(argv) < 2 or argv[1] not in MODES:
        fail("Usage: bash install.sh <mode> [answers] [...]\nModes: " + ", ".join(MODES))
    mode = argv[1]

    if mode == "--version":
        print("matrix-element-call-recorder installer", VERSION)
        raise SystemExit(0)

    if mode == "--sanitize":
        if "--out" not in argv:
            fail("--sanitize requires --out <directory>")
        out = argv[argv.index("--out") + 1]
        raise SystemExit(sanitize_mod.run(str(SOURCE_ROOT), out))

    # Every other mode needs an answers file.
    if len(argv) < 3:
        fail("Mode %s requires an answers file path" % mode)
    answers_path = Path(argv[2]).resolve()
    try:
        a = load_answers(answers_path)
    except answers_mod.AnswersError as exc:
        # Same contract as the __main__ block: an invalid answers file is a
        # SystemExit with the message, not a raw exception traceback.
        fail(exc)

    if mode == "--import-secrets":
        root = Path(a.raw("INSTALL_DIR")).resolve()
        users = a.users(a.raw("DOMAIN")) or ["@" + a.raw("RECORDER_USER") + ":" + a.raw("DOMAIN")]
        locals_ = [u.lstrip("@").split(":")[0] for u in users]
        found, _written, _paths = secrets_mod.run(a, root, locals_)
        raise SystemExit(0 if found else 1)

    if mode == "--doctor":
        doctor(answers_path)
        raise SystemExit(0)

    root, certs, domain, worker_count, ports, url = validate_common(a, answers_path)

    if mode == "--check":
        # TLS must be validated here too (in a read-only temp directory):
        # --check is the place to catch a self-signed certificate, a wrong
        # hostname or a mismatched private key BEFORE anything is deployed.
        normalize_tls(certs, domain)
        print("CHECK OK: configuration, certificates and basic conditions verified.")
        print("Image availability and E2EE recording itself are not confirmed by this check.")
        raise SystemExit(0)

    if mode == "--install":
        prepared_tls = normalize_tls(certs, domain)
        existing_install = (root / ".installer-config-sha256").is_file()
        # The answers file itself is allowed to live inside INSTALL_DIR;
        # anything else in a marker-less directory means it is foreign.
        if not existing_install and root.exists() and \
                any(p != answers_path for p in root.iterdir()):
            fail("INSTALL_DIR already exists and does not belong to this installer.")
        check_install_marker(root, a, creating=True)
        compose_file = deploy(root, a, domain, worker_count, ports, certs, prepared_tls)
        save_marker(root, a)
        verify(root, a, domain, ports)
        print("\nINSTALLATION CHECKS PASSED")
        print("Element:   " + url + "/")
        print("Admin:     " + url + "/synapse-admin/")
        print("Recordings:" + url + "/recordings/")
        print("Admin password file:    " + str(root / "config/secrets/admin.password"))
        print("Recorder password file: " + str(root / "config/secrets/recorder.password"))
        print("Logs: docker compose -f " + str(compose_file) + " logs --tail=100")
        print("E2EE RECORDING IS NOT YET VERIFIED: perform a real conference recording test.")
        raise SystemExit(0)

    if mode == "--verify":
        verify(root, a, domain, ports)
        raise SystemExit(0)

    if mode == "--uninstall":
        uninstall(root, root / "compose.json")
        raise SystemExit(0)

    if mode == "--save-images":
        target = Path(argv[3]).resolve() if len(argv) > 3 else Path.cwd() / "images"
        save_images(root, target)
        raise SystemExit(0)

    fail("Unhandled mode: " + mode)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except answers_mod.AnswersError as exc:
        raise SystemExit("ERROR: " + str(exc))















