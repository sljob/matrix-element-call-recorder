"""Monolith installer answers file: parsing, schema, passwords.

Ported from addons/plugin-recorder-nginx 3.4.1-rc8 (backport 0.2.0-rc1).
Three failures of the old parser were exactly here, so parsing is covered
by tests:

1. an inline comment after the value:
       NGINX_MODE="standalone"      # comment
   The old parser took everything after '=' as-is.
2. ${VAR} inside a value, where VAR is defined EARLIER in the same file.
3. a junk line (docker pull output, a log line) that ended up in the
   answers file. Such a line must be reported with its line number and the
   installation must stop: guessing the contents of an answers file is not
   allowed.

No secrets in command-line arguments: only the answers file itself.
Bot passwords are read from separate 0600 files (see passwords()).
"""

import json
import os
import re
import stat

KEY_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")
VAR_RE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")


class AnswersError(RuntimeError):
    pass


def _unquote(raw, key, lineno, errors):
    """The value after '=' respecting quotes and an inline comment."""
    raw = raw.strip()
    if not raw:
        return ""
    quote = raw[0]
    if quote in ("'", '"'):
        out = []
        i = 1
        closed = False
        while i < len(raw):
            ch = raw[i]
            if quote == '"' and ch == "\\" and i + 1 < len(raw):
                out.append(raw[i + 1])
                i += 2
                continue
            if ch == quote:
                closed = True
                i += 1
                break
            out.append(ch)
            i += 1
        tail = raw[i:].strip()
        if not closed:
            errors.append((lineno, "unclosed %s quote in value %s" % (quote, key)))
        elif tail and not tail.startswith("#"):
            errors.append((lineno, "junk after the closing quote in %s: %s"
                           % (key, "[hidden]" if "PASSWORD" in key else tail[:70])))
        return "".join(out)

    # Unquoted: a comment starts at '#' in the beginning of a word:
    # a=b#c is part of the value, a=b #c is a comment.
    cut = None
    for m in re.finditer(r"#", raw):
        if m.start() == 0 or raw[m.start() - 1].isspace():
            cut = m.start()
            break
    return (raw if cut is None else raw[:cut]).strip()


def _expand(value, known, depth=0):
    """Substitute ${VAR} / $VAR from already parsed values."""
    if depth > 8 or "$" not in value:
        return value

    def repl(m):
        name = m.group(1) or m.group(2)
        if name in known:
            return _expand(str(known[name]), known, depth + 1)
        return m.group(0)

    return VAR_RE.sub(repl, value)


def parse_file(path):
    """(values, warnings) or AnswersError with exact line numbers."""
    if not os.path.isfile(path):
        raise AnswersError("answers file not found: %s" % path)
    values, errors, warnings, seen = {}, [], [], {}
    try:
        fh = open(path, encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        raise AnswersError("cannot read %s: %s" % (path, exc)) from None
    with fh:
        for lineno, raw in enumerate(fh, 1):
            line = raw.rstrip("\r\n")
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            m = KEY_RE.match(line)
            if not m:
                errors.append((lineno, text[:140]))
                continue
            key, raw_value = m.group(1), m.group(2)
            value = _unquote(raw_value, key, lineno, errors)
            if key not in ("RECORDER_BOT_PASSWORDS", "RECORDER_BOT_PASSWORDS_JSON"):
                value = _expand(value, values)
            if key in seen:
                warnings.append("%s is set twice (lines %d and %d); the value from line %d is used"
                                % (key, seen[key], lineno, lineno))
            seen[key] = lineno
            values[key] = value

    if errors:
        raise AnswersError(_format_errors(path, errors))
    return values, warnings


def _format_errors(path, errors):
    head = ["", "Answers file was not parsed: %s" % path, ""]
    for lineno, text in errors[:20]:
        head.append("  line %-4d %s" % (lineno, text))
    if len(errors) > 20:
        head.append("  ... and %d more lines" % (len(errors) - 20))
    head += [
        "",
        "  Every line of the answers file is KEY=VALUE or a comment (#).",
        "  It looks like command output or a log line got into the file: that",
        "  happens when installer output is redirected into answers.conf via > or tee.",
        "  Remove such lines or put '#' at the beginning.",
        "",
        "  The installer does not guess the contents of the answers file:",
        "  a wrong answers file yields a wrong installation.",
    ]
    return "\n".join(head)


# --------------------------------------------------------------------------
# aliases: legacy key names from earlier releases are accepted unchanged
# --------------------------------------------------------------------------
ALIASES = {
    "RECORDER_BOT_PASSWORD": "RECORDER_BOT_PASSWORDS",
    "RECORDER_PASSWORDS": "RECORDER_BOT_PASSWORDS",
    "RECORDER_BOT_USER": "RECORDER_BOT_USERS",
}

# values that are "set" but mean "decide yourself"
AUTO_VALUES = {"", "auto", "none", "null", "-"}


def is_auto(value):
    return str(value).strip().lower() in AUTO_VALUES


class Answers(dict):
    """dict with typed getters; never writes anything to disk."""

    def __init__(self, values=None, source=""):
        super().__init__(values or {})
        self.source = source
        self.notes = []
        self.password_files = []

    @staticmethod
    def load(path, overrides=None):
        values, warnings = parse_file(path)
        notes = list(warnings)
        result = {}
        for key, value in values.items():
            target = ALIASES.get(key, key)
            if target != key:
                notes.append("%s -> %s (legacy name, using %s)" % (key, target, target))
            result[target] = value
        a = Answers(result, path)
        a.notes = notes
        for key, value in (overrides or {}).items():
            if value is not None:
                a[key] = value
        a.check()
        return a

    # --- getters ----------------------------------------------------------
    def s(self, key, default=""):
        value = self.get(key, default)
        if value is None:
            return default
        value = str(value)
        return default if is_auto(value) else value.strip()

    def raw(self, key, default=""):
        # KEY="" (empty quotes) is the same as the key not being set.
        value = str(self.get(key, default) or "").strip()
        if value in ('""', "''"):
            value = ""
        return value or default

    def i(self, key, default):
        value = self.s(key, "")
        if not value:
            return default
        try:
            return int(value)
        except ValueError:
            raise AnswersError("%s must be an integer, got %r" % (key, value)) from None

    def b(self, key, default=False):
        value = self.s(key, "")
        if not value:
            return default
        return value.lower() in ("1", "true", "yes", "on")

    def as_path(self, key, default=""):
        value = self.s(key, "")
        return os.path.abspath(os.path.expanduser(value)) if value else default

    def enum(self, key, allowed, default):
        value = self.s(key, "") or default
        value = value.strip().lower()
        if value not in allowed:
            raise AnswersError("%s must be one of %s, got %r"
                               % (key, "|".join(allowed), value))
        return value

    # --- checks that are visible before docker is even touched ------------
    def check(self):
        """Strict key validation against SCHEMA.

        Unknown keys were silently accepted, which let a typo like
        ADMIN_USERZ or a key that only answers.example knows produce an
        installation that silently ignored it. Now this is a hard error that
        lists the offending keys and points at the allowed key set.
        Optional addon keys (for example STAFF_DIRECTORY_ENABLED) are part of
        SCHEMA and keep working.
        """
        unknown = [k for k in self if k not in SCHEMA]
        if unknown:
            raise AnswersError(
                "Unknown answers keys (typo or from another release?): %s\n"
                "  Every key must be one of the documented ones in answers.example.\n"
                "  Allowed keys: %s"
                % (", ".join(sorted(unknown)), ", ".join(sorted(SCHEMA))))

    # --- secrets ----------------------------------------------------------
    def passwords(self):
        """Bot passwords. Tokens are not supported in any form.

        Returns a list of passwords (one per account) or an empty list,
        which means "generate on first install". Exactly one source:
        RECORDER_BOT_PASSWORD_FILES (0600 files, recommended) >
        RECORDER_BOT_PASSWORDS_JSON > RECORDER_BOT_PASSWORDS (CSV).
        """
        for banned in ("RECORDER_BOT_ACCESS_TOKENS", "RECORDER_BOT_ACCESS_TOKENS_JSON",
                       "SYNAPSE_ADMIN_TOKEN_FILE", "RECORDER_TOKEN"):
            if self.raw(banned):
                raise AnswersError(
                    "%s is not supported: the installer only works with the bot password.\n"
                    "  Remove the key from the answers file and set RECORDER_BOT_PASSWORD_FILES.\n"
                    "  The password is passed as a 0600 file, not as a command argument." % banned)
        files = self.raw("RECORDER_BOT_PASSWORD_FILES")
        raw = self.raw("RECORDER_BOT_PASSWORDS")
        if sum(bool(v) for v in (files, raw, self.raw("RECORDER_BOT_PASSWORDS_JSON"))) > 1:
            names = [n for n, v in (("RECORDER_BOT_PASSWORD_FILES", files),
                                    ("RECORDER_BOT_PASSWORDS_JSON", self.raw("RECORDER_BOT_PASSWORDS_JSON")),
                                    ("RECORDER_BOT_PASSWORDS", raw)) if v]
            raise AnswersError("Several password sources are set: %s. Keep only one "
                               "(RECORDER_BOT_PASSWORD_FILES is recommended) and remove or "
                               "empty the other keys." % ", ".join(names))
        self.password_files = []
        if files:
            result = []
            for index, path in enumerate(files.split(","), 1):
                path = path.strip()
                if not path:
                    continue
                if not os.path.isabs(path):
                    raise AnswersError("An absolute path to password file #%d is required" % index)
                if not os.path.isfile(path):
                    raise AnswersError(
                        "Password file #{index} not found: {path}\n"
                        "  This must be YOUR file with the bot account password (one line, mode 0600).\n"
                        "  Create it: install -m 600 /dev/null {path} && nano {path}\n"
                        "  Or recover passwords from an old installation: bash install.sh --import-secrets {src}"
                        .format(index=index, path=path, src=self.source or "<answers>"))
                try:
                    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                    with os.fdopen(fd, "rb") as fh:
                        st = os.fstat(fh.fileno())
                        if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077:
                            raise AnswersError("Check the 0600 mode of password file #%d: %s" % (index, path))
                        data = fh.read(8193)
                    if len(data) > 8192:
                        raise ValueError()
                    value = data.decode("utf8").removesuffix("\n").removesuffix("\r")
                    if not value or any(c in value for c in "\0\r\n"):
                        raise ValueError()
                except (OSError, ValueError):
                    raise AnswersError("Password file #%d is not readable as a single UTF-8 line: %s"
                                       % (index, path)) from None
                result.append(value)
                self.password_files.append(path)
            return result
        if self.raw("RECORDER_BOT_PASSWORDS_JSON"):
            try:
                values = json.loads(self.raw("RECORDER_BOT_PASSWORDS_JSON"))
            except ValueError:
                raise AnswersError("RECORDER_BOT_PASSWORDS_JSON must be a JSON array of strings") from None
            if not isinstance(values, list) or not all(isinstance(v, str) and v for v in values):
                raise AnswersError("RECORDER_BOT_PASSWORDS_JSON must contain non-empty strings")
            return [v for v in values if v]
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        if parts:
            users_n = len([u for u in (self.raw("RECORDER_BOT_USERS") or "").split(",") if u.strip()]) \
                or self.i("RECORDING_WORKERS", 2)
            if len(parts) != users_n:
                raise AnswersError(
                    "RECORDER_BOT_PASSWORDS: %d passwords, %d accounts. If a password contains a "
                    "comma this format does not fit; use RECORDER_BOT_PASSWORD_FILES "
                    "(one 0600 file per account)." % (len(parts), users_n))
        return parts

    def users(self, domain):
        """Bot MXIDs from RECORDER_BOT_USERS; empty = the engine invents names."""
        raw = self.raw("RECORDER_BOT_USERS")
        names = [u.strip() for u in raw.split(",") if u.strip()]
        out = []
        for name in names:
            out.append(name if name.startswith("@") and ":" in name
                       else "@%s:%s" % (name.lstrip("@").split(":")[0], domain))
        return out

    def redacted(self):
        """Answers without secrets - for reports and logs."""
        secret = {"RECORDER_BOT_PASSWORDS", "RECORDER_BOT_PASSWORDS_JSON",
                  "ADMIN_PASSWORD", "RECORDER_PASSWORD", "POSTGRES_PASSWORD",
                  "LIVEKIT_SECRET", "LIVEKIT_KEY"}
        return {k: ("***" if k in secret and v else v) for k, v in sorted(self.items())}

# --------------------------------------------------------------------------
# schema: every key read by the installer code is declared here
# rc8 fix: the installer used to print "keys outside the schema" for keys it
# reads itself, making a correct answers file look broken.
# --------------------------------------------------------------------------
SCHEMA = {
    # action and language
    "INSTALL_LANGUAGE": "ru|en",
    "SOURCE_COMMIT": "full 40-character commit SHA with the published sources",
    # server identity
    "DOMAIN": "public domain",
    "HOSTNAME": "hostname (defaults to DOMAIN)",
    "SERVER_IP": "LAN IP of the new server",
    "SYNAPSE_SERVER_NAME": "Synapse server_name (v0.x = DOMAIN)",
    "INSTALL_DIR": "installation directory under /opt",
    # accounts
    "ADMIN_USER": "local part of the admin MXID",
    "ADMIN_PASSWORD": "admin password (empty = generate)",
    "RECORDER_USER": "local part of the recording bot",
    "RECORDER_PASSWORD": "first bot password (empty = generate)",
    "POSTGRES_USER": "PostgreSQL user",
    "POSTGRES_PASSWORD": "PostgreSQL password (empty = generate; stored 0600 in config/secrets/postgres.password)",
    "POSTGRES_DB": "PostgreSQL database",
    # bot passwords: 0600 files only
    "RECORDER_BOT_USERS": "bot accounts (existing, comma-separated)",
    "RECORDER_BOT_PASSWORD_FILES": "0600 password files, one per bot",
    "RECORDER_BOT_PASSWORD_DIR": "directory of bot-N.password files for --import-secrets",
    "RECORDER_BOT_PASSWORDS": "CSV passwords (not recommended)",
    "RECORDER_BOT_PASSWORDS_JSON": "passwords as a JSON array",
    "STRICT_ACCOUNTS": "true = a failed bot login stops the installation",
    # TLS
    "TLS_CERT_FILE": "certificate (path)",
    "TLS_KEY_FILE": "key (path)",
    "CA_CERT_FILE": "CA (path)",
    # ports (loopback/local)
    "RECORDER_API_PORT": "recording controller on 127.0.0.1 (default 8788)",
    "SOCAT_PORT": "local Element Call port (8090)",
    "RECORDINGS_WEB_PORT": "recordings archive port (8899)",
    "SYNAPSE_LOCAL_PORT": "local Synapse port (18008)",
    "LIVEKIT_LOCAL_PORT": "local LiveKit port (17880)",
    # recording
    "RECORDING_WORKERS": "2 or 4 workers",
    "RECORDING_MIN_POWER_LEVEL": "minimum power level to start a recording",
    "OPENID_VERIFY": "on|off - verification of one-time OpenID tokens",
    # Element Web
    "ELEMENT_MODULE_LEGACY": "true = legacy HTML injection of the button instead of the Module API",
    # Synapse
    "USER_DIRECTORY_SEARCH_ALL_USERS": "true = search all users (privacy!)",
    # images
    "IMAGE_SOURCE": "auto|pull|local|archive - how to obtain official images",
    "IMAGE_ARCHIVE": "directory with .tar images for docker load",
    "ELEMENT_WEB_IMAGE": "Element Web image",
    "ELEMENT_CALL_IMAGE": "Element Call image",
    "SYNAPSE_IMAGE": "Synapse image",
    "POSTGRES_IMAGE": "PostgreSQL image",
    "LIVEKIT_IMAGE": "LiveKit image",
    "TRAEFIK_IMAGE": "Traefik image",
    "JWT_IMAGE": "lk-jwt-service image",
    "ADMIN_IMAGE": "synapse-admin image",
    "NGINX_IMAGE": "nginx image",
    # LiveKit
    "LIVEKIT_KEY": "LiveKit key (empty = generate)",
    "LIVEKIT_SECRET": "LiveKit secret (empty = generate)",
    # optional addon
    "STAFF_DIRECTORY_ENABLED": "true|false - staff directory",
    # Nextcloud zero-copy recording export
    "NEXTCLOUD_EXPORT_ENABLED": "true|false - write recordings directly to Nextcloud",
    "NEXTCLOUD_RECORDINGS_PATH": "host path to recordings-publisher files (e.g. /srv/nextcloud/data/recordings-publisher/files/Webinars)",
    "NEXTCLOUD_CONTAINER_NAME": "Nextcloud app container name for occ files:scan",
    "NEXTCLOUD_SCAN_TRIGGER_PATH": "host path for .scan-trigger files (default: NEXTCLOUD_RECORDINGS_PATH/..)",
    "NEXTCLOUD_RETENTION_DAYS": "retention days for webinar recordings (default 90)",
    "NEXTCLOUD_UID": "UID of Nextcloud www-data user inside container (default 33)",
    "NEXTCLOUD_GID": "GID of Nextcloud www-data user inside container (default 33)",
}

DEFAULTS = {
    "INSTALL_LANGUAGE": "ru",
    "RECORDER_API_PORT": "8788",
    "SOCAT_PORT": "8090",
    "RECORDINGS_WEB_PORT": "8899",
    "SYNAPSE_LOCAL_PORT": "18008",
    "LIVEKIT_LOCAL_PORT": "17880",
    "RECORDING_WORKERS": "4",
    "RECORDING_MIN_POWER_LEVEL": "50",
    "OPENID_VERIFY": "on",
    "ELEMENT_MODULE_LEGACY": "false",
    "USER_DIRECTORY_SEARCH_ALL_USERS": "false",
    "STRICT_ACCOUNTS": "false",
    "IMAGE_SOURCE": "auto",
    "INSTALL_DIR": "/opt/element-stack",
    "STAFF_DIRECTORY_ENABLED": "false",
    "POSTGRES_USER": "synapse",
    "POSTGRES_DB": "synapse",
    "ADMIN_USER": "admin",
    "RECORDER_USER": "recorder",
    "NEXTCLOUD_EXPORT_ENABLED": "false",
    "NEXTCLOUD_RECORDINGS_PATH": "/srv/nextcloud/data/recordings-publisher/files/Webinars",
    "NEXTCLOUD_CONTAINER_NAME": "",
    "NEXTCLOUD_SCAN_TRIGGER_PATH": "",
    "NEXTCLOUD_RETENTION_DAYS": "90",
    "NEXTCLOUD_UID": "33",
    "NEXTCLOUD_GID": "33",
}

