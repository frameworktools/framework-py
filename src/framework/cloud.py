"""Framework Cloud (framework.pub, or a self-hosted server). Everything here is opt-in.

Nothing contacts a server unless you log in or the project was set up from
the cloud. Data files and code are never uploaded: the cloud receives your
settings document, project names, file digests for the integrity ledger,
and documents you publish.

The server is resolved per call, as in R:

- User calls (settings, sync, ``new(key=...)``): the ``url`` argument, then
  ``FW_CLOUD_URL``, then the server saved by the last login (``cloud_login()``,
  ``fw login``, or R's ``cloud_login()``).
- Project calls (publishing, the ledger): the ``url`` argument, then
  ``FW_CLOUD_URL`` in the project's ``.env``, then the environment variable,
  then the saved login. A project token is only valid on the server that
  issued it. A project whose ``.env`` has ``FW_PROJECT_TOKEN`` but no
  ``FW_CLOUD_URL`` never uses the saved login: these calls raise
  ``ProjectServerMissingError``. When saved logins name different servers,
  they stop instead of guessing.
- Every call that writes a new ``FW_PROJECT_TOKEN`` also writes
  ``FW_CLOUD_URL``, the server that issued it.
- With nothing set, calls raise ``NoServerError``. Only ``cloud_login()``
  falls back to https://framework.pub, which its notice names before
  connecting. Using the public cloud is always the user's choice.

Plain ``http`` is accepted only for localhost.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import mimetypes
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import warnings
import webbrowser
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

import httpx
import pandas as pd

from framework import _keychain, _secretservice, _wincred, _yaml, db, dotenv
from framework._log import inform, show_messages
from framework._paths import rendered_page
from framework._private import confirm_private_upload
from framework.config_home import config_dir, ensure_config_dir, r_config_dir
from framework.errors import FrameworkError, FrameworkWarning
from framework.integrity import file_hash
from framework.project import find_settings_file

DEFAULT_URL = "https://framework.pub"
LEGACY_SERVICE = "framework.pub"
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "[::1]")
_TIMEOUT = 30.0


class CloudError(FrameworkError):
    """A Framework Cloud request failed.

    ``status`` is the HTTP status of the reply, or None when there was no reply.
    """

    status: int | None = None


class NoServerError(CloudError):
    """Nothing names a server: no ``url``, no ``FW_CLOUD_URL``, and no saved login."""


class AmbiguousServerError(CloudError):
    """A project call found logins to several servers and nothing naming the project's."""


class ProjectServerMissingError(CloudError):
    """A project's ``.env`` has ``FW_PROJECT_TOKEN`` but no ``FW_CLOUD_URL``.

    The token is only valid on the server that issued it, so project calls stop
    instead of using the saved login. Not a ``NoServerError``, so code that
    treats "no server" as "not signed in" still surfaces it.
    """


class ProjectNotLinkedError(CloudError):
    """A project call found no project token, in the environment or the project's ``.env``.

    A cloned repository has no ``.env``, so it stays unlinked until ``fw project link``.
    """


PROJECT_NOT_LINKED = (
    "This project isn't linked to Framework Cloud (no FW_PROJECT_TOKEN in the environment "
    "or .env). Link it with: fw project link --from SLUG. fw projects list shows the slugs."
)

PROJECT_SERVER_MISSING = (
    "This project's .env has FW_PROJECT_TOKEN but no FW_CLOUD_URL, so it does not say which "
    "Framework Cloud server issued the token. Add FW_CLOUD_URL=<server> to .env, or pass "
    'url="<server>".'
)


def _version() -> str:
    from framework import __version__

    return __version__


# Servers --------------------------------------------------------------------------


def _authority(url: str) -> str:
    authority = re.sub(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", "", url)
    authority = re.sub(r"[/?#].*$", "", authority)
    return re.sub(r"^.*@", "", authority).lower()


def hostname(url: str) -> str:
    """The host without scheme, port, path, or user info."""
    authority = _authority(url)
    if authority.startswith("["):
        return authority.split("]")[0] + "]"
    return authority.split(":")[0]


def host(url: str) -> str:
    """Host and port as people read them (``localhost:8080``). Keys the stored token."""
    return _authority(url)


def normalize_url(url: str) -> str:
    """Tidy a server URL and refuse plain http except for localhost."""
    url = url.strip().rstrip("/")
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url):
        url = f"https://{url}"
    scheme = url.split("://", 1)[0].lower()
    name = hostname(url)
    if not name:
        raise CloudError(f"Not a server URL: {url}")
    if scheme == "http":
        if name not in _LOCAL_HOSTS:
            raise CloudError(
                f"Refusing plain http for {name}. Use https, or http only for localhost "
                "and 127.0.0.1 (single-user mode)."
            )
    elif scheme != "https":
        raise CloudError(f"Server URLs must start with https:// (got {scheme}://).")
    return url


def is_default(url: str) -> bool:
    return host(url) == host(DEFAULT_URL)


def _saved_urls() -> list[str]:
    """Every server a login saved in fw's and R's cloud.yml, the most recent first.

    URLs are normalized and duplicates dropped. The most recently written file
    comes first, so the last login in any tool counts. On a tie fw's folder
    comes first. fw and R use the same rule.
    """
    found: list[tuple[int, str]] = []
    for folder in dict.fromkeys((config_dir(), r_config_dir())):
        path = folder / "cloud.yml"
        if not path.is_file():
            continue
        data = _yaml.read(path)
        server = data.get("server") if isinstance(data, dict) else None
        if isinstance(server, str) and server:
            found.append((path.stat().st_mtime_ns, normalize_url(server)))
    found.sort(key=lambda item: -item[0])
    return list(dict.fromkeys(url for _, url in found))


def _project_dir(project_dir: str | Path | None) -> Path | None:
    if project_dir is not None:
        return Path(project_dir)
    found = find_settings_file()
    return found.parent if found else None


def _project_env(key: str, project_dir: str | Path | None = None) -> str | None:
    root = _project_dir(project_dir)
    return dotenv.value(root / ".env", key) if root else None


@dataclass(frozen=True)
class Server:
    url: str
    source: str


def cloud_server(
    url: str | None = None, scope: str = "user", project_dir: str | Path | None = None
) -> Server:
    """Which server a call uses, and where that setting came from.

    ``scope`` is ``"user"``, ``"project"``, or ``"login"``. Raises
    ``NoServerError`` when nothing names a server, except for ``"login"``,
    which falls back to https://framework.pub. A project whose ``.env`` has
    ``FW_PROJECT_TOKEN`` but no ``FW_CLOUD_URL`` never uses the saved login:
    without the ``url`` argument or the ``FW_CLOUD_URL`` environment variable,
    project calls raise ``ProjectServerMissingError``.
    """
    candidates: list[tuple[str | None, str]] = [(url, "the url argument")]
    if scope == "project":
        candidates.append((_project_env("FW_CLOUD_URL", project_dir), "the project's .env"))
    candidates.append((os.environ.get("FW_CLOUD_URL"), "the FW_CLOUD_URL environment variable"))
    for value, source in candidates:
        if value:
            return Server(normalize_url(str(value)), source)
    if scope == "project" and _project_env("FW_PROJECT_TOKEN", project_dir):
        raise ProjectServerMissingError(PROJECT_SERVER_MISSING)

    saved = _saved_urls()
    if len(saved) == 1 or (saved and scope != "project"):
        return Server(saved[0], "your cloud_login() default")
    if saved:
        hosts = " and ".join(host(u) for u in saved)
        raise AmbiguousServerError(
            "This project does not say which Framework Cloud server it uses: its .env has no "
            f"FW_CLOUD_URL, and you are logged in to {hosts}. Add FW_CLOUD_URL=<server> to the "
            "project's .env, or set FW_CLOUD_URL."
        )
    if scope == "login":
        return Server(DEFAULT_URL, "the cloud_login() default")
    where = (
        "This project's .env has no FW_CLOUD_URL and you have not logged in. "
        "Add FW_CLOUD_URL=<server> to .env, or log in"
        if scope == "project"
        else "Log in"
    )
    raise NoServerError(
        f"No Framework Cloud server is chosen. {where} with fw.cloud_login() (framework.pub) "
        'or fw.cloud_login(url="<server>"), or set FW_CLOUD_URL.'
    )


# Tokens ---------------------------------------------------------------------------


def keyring_service(url: str) -> str:
    return f"framework-cloud:{host(url)}"


def token_file_name(url: str) -> str:
    if is_default(url):
        return "cloud-token"
    return "cloud-token-" + re.sub(r"[^a-z0-9.-]", "_", host(url))


def _legacy_token_file() -> Path:
    return Path.home() / ".secrets" / "framework" / "token"


def _read_token_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    first = path.read_text(encoding="utf-8").splitlines()
    token = first[0].strip() if first else ""
    return token or None


def _write_token_file(path: Path, token: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Created 0600, so the token is never readable by others, even while it is written
    handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(handle, "w", encoding="utf-8") as stream:
        stream.write(f"{token}\n")
    path.chmod(0o600)


# Windows and Linux entries are read and written in R's format, so R, fw,
# and Python share one entry per server. On macOS, /usr/bin/security reads and
# writes them, as fw does, so the Keychain never asks for access.


def _keyring_get(service: str) -> str | None:
    if sys.platform == "darwin":
        return _keychain.get(service, "token")
    if sys.platform == "win32":
        return _wincred.get(service, "token")
    if sys.platform == "linux":
        try:
            return _secretservice.get(service, "token")
        except Exception:
            pass
    try:
        import keyring

        value = keyring.get_password(service, "token")
    except Exception:
        return None
    return str(value) if value else None


def _keyring_set(service: str, token: str) -> bool:
    if sys.platform == "darwin":
        return _keychain.set(service, "token", token)
    try:
        if sys.platform == "win32":
            _wincred.set(service, "token", token)
        elif sys.platform == "linux":
            _secretservice.set(service, "token", token)
        else:
            import keyring

            keyring.set_password(service, "token", token)
    except Exception:
        return False
    return True


def _keyring_delete(service: str) -> bool:
    if sys.platform == "darwin":
        return _keychain.delete(service, "token")
    try:
        if sys.platform == "win32":
            return _wincred.delete(service, "token")
        if sys.platform == "linux":
            return _secretservice.delete(service, "token")
        import keyring

        keyring.delete_password(service, "token")
    except Exception:
        return False
    return True


def cloud_token(url: str) -> str | None:
    """The stored token for a server.

    ``FW_CLOUD_TOKEN``, then ``FW_TOKEN_FILE`` (authoritative when set), then
    the system keyring, then the token file in Python's config folder, then
    the one in R's. For framework.pub, the older keyring service and
    ``~/.secrets/framework/token`` are read last.
    """
    if os.environ.get("FW_CLOUD_TOKEN"):
        return os.environ["FW_CLOUD_TOKEN"]
    if os.environ.get("FW_TOKEN_FILE"):
        return _read_token_file(Path(os.environ["FW_TOKEN_FILE"]).expanduser())
    token = _keyring_get(keyring_service(url))
    if token is None and is_default(url):
        token = _keyring_get(LEGACY_SERVICE)
    for folder in (config_dir(), r_config_dir()):
        token = token or _read_token_file(folder / token_file_name(url))
    if token is None and is_default(url):
        token = _read_token_file(_legacy_token_file())
    return token


def login_hint(url: str) -> str:
    """How to connect to ``url``: browser login first, a pasted token for scripts.

    ``cloud_status()`` and every call that needs a token give the same advice.
    """
    where = "" if is_default(url) else f'url="{url}"'
    browser = f"fw.cloud_login({where})"
    token = f'fw.cloud_login("fw_...", {where})' if where else 'fw.cloud_login("fw_...")'
    return (
        f"Run {browser} to approve this computer in your browser, or create a token at "
        f"{url}/tokens and run {token}."
    )


def _require_token(url: str) -> str:
    token = cloud_token(url)
    if token is None:
        raise CloudError(f"No cloud token found for {host(url)}. {login_hint(url)}")
    return token


def project_token(project_dir: str | Path | None = None) -> str | None:
    """The project's cloud key: ``FW_PROJECT_TOKEN``, then the project's ``.env``."""
    return os.environ.get("FW_PROJECT_TOKEN") or _project_env("FW_PROJECT_TOKEN", project_dir)


def _require_project_token() -> str:
    token = project_token()
    if token is None:
        raise ProjectNotLinkedError(PROJECT_NOT_LINKED)
    return token


# Requests ---------------------------------------------------------------------------


# Tests replace the transport to answer requests without a network.
_transport: httpx.BaseTransport | None = None


def _client() -> httpx.Client:
    return httpx.Client(
        transport=_transport,
        timeout=_TIMEOUT,
        verify=not os.environ.get("FW_CLOUD_INSECURE"),
        headers={"Accept": "application/json", "User-Agent": f"framework-py/{_version()}"},
    )


class CloudOfflineError(CloudError):
    """The server couldn't be reached: a network error, a timeout, or a 5xx reply.

    401 and 403 are authentication errors, never offline.
    """


class _MissingEndpointError(CloudError):
    """HTTP 404 or 405: an older server without this endpoint."""


class CloudConflictError(CloudError):
    """HTTP 409: what was sent was based on a version the server has moved past.

    ``body`` is the reply, such as ``{"message": ..., "revision": ...}``.
    """

    def __init__(self, message: str, body: dict[str, Any]) -> None:
        super().__init__(message)
        self.body = body


def _error(response: httpx.Response, what: str) -> CloudError:
    try:
        body = response.json()
    except Exception:
        body = None
    body = body if isinstance(body, dict) else {}
    message = body.get("message") or f"{what} failed (HTTP {response.status_code})"
    # A 422 lists each problem by field
    errors = body.get("errors")
    if isinstance(errors, dict):
        details = [
            f"  - {field}: {text}"
            for field, texts in errors.items()
            for text in (texts if isinstance(texts, list) else [texts])
            if str(text) not in str(message)
        ]
        if details:
            message = "\n".join([str(message), *details])
    error: CloudError
    if response.status_code in (404, 405):
        error = _MissingEndpointError(str(message))
    elif response.status_code == 409:
        error = CloudConflictError(str(message), body)
    elif response.status_code >= 500:
        error = CloudOfflineError(str(message))
    else:
        error = CloudError(str(message))
    error.status = response.status_code
    return error


def api(
    path: str,
    token: str,
    url: str,
    method: str = "GET",
    body: Mapping[str, Any] | None = None,
) -> Any:
    """Call the cloud API and return the decoded JSON."""
    return _request(path, token, url, method, body).json()


def _request(
    path: str,
    token: str,
    url: str,
    method: str = "GET",
    body: Mapping[str, Any] | None = None,
) -> httpx.Response:
    try:
        with _client() as client:
            response = client.request(
                method,
                f"{url}{path}",
                json=body,
                headers={"Authorization": f"Bearer {token}"},
            )
    except httpx.HTTPError as error:
        raise CloudOfflineError(f"Could not reach {host(url)}: {error}") from error
    if response.is_error:
        raise _error(response, "Cloud request")
    return response


def resolve_choices(
    body: Mapping[str, Any], token: str, url: str
) -> tuple[dict[str, Any], str | None]:
    """Resolve project choices on the cloud: the envelope and the defaults revision.

    Each Framework-Notice header is shown as a message.
    """
    response = _request("/api/v1/resolve", token, url, method="POST", body=body)
    for notice in response.headers.get_list("Framework-Notice"):
        inform(notice)
    envelope = response.json()
    if not isinstance(envelope, dict):
        raise CloudError("The server returned an unexpected project definition.")
    return envelope, response.headers.get("Framework-Defaults-Revision")


# Logging in ---------------------------------------------------------------------------


def consent_notice(url: str) -> str:
    return (
        f"Connecting this machine to {url} enables cloud features\n"
        "that send data to that service when you use them:\n"
        "  - settings sync: your Framework settings document (cloud_sync())\n"
        "  - project registration: project name, type, and language (new())\n"
        "  - integrity ledger: file digests, sizes, and this machine's hostname\n"
        "    (data_save(); opt out any time with FW_LEDGER=off)\n"
        "  - publishing: documents you explicitly publish()\n"
        "Your data files themselves are never uploaded unless you publish them.\n"
        f"Details: {url}/privacy\n"
    )


# Tests replace the pause between approval checks.
_sleep = time.sleep


def _device_login(server: str, browser: bool) -> str:
    """Approve this machine in the browser and return the new token.

    The same flow as ``fw login`` and Stata's ``fw_login``: the server issues a
    short code, you approve it on the server's page, and the token comes back
    here. Nothing is typed or pasted.
    """
    name = host(server)
    try:
        with _client() as client:
            response = client.post(
                f"{server}/api/v1/cli/device", json={"client_name": f"Python on {platform.node()}"}
            )
    except httpx.HTTPError as error:
        raise CloudOfflineError(f"Could not reach {name}: {error}") from error
    if response.status_code in (404, 405):
        raise CloudError(
            f"{name} does not offer browser login. Create a token at {server}/tokens, "
            "then call cloud_login(token)."
        )
    if response.is_error:
        raise _error(response, "Browser login")
    start = response.json()
    code = start["device_code"]
    page = start.get("verification_url_complete") or start["verification_url"]
    interval = int(start.get("interval") or 5)
    expires = int(start.get("expires_in") or 600)
    print(
        f"Approve this computer in your browser.\n  Code: {start.get('user_code', '')}\n"
        f"  Page: {page}\nWaiting for approval. Press Ctrl+C to stop.",
        file=sys.stderr,
    )
    if browser:
        # A missing browser only means opening the link by hand.
        with contextlib.suppress(Exception):
            webbrowser.open(page)
    waited = 0
    while waited < expires:
        _sleep(interval)
        waited += interval
        try:
            with _client() as client:
                response = client.post(
                    f"{server}/api/v1/cli/device/token", json={"device_code": code}
                )
        except httpx.HTTPError as error:
            raise CloudOfflineError(f"Could not reach {name}: {error}") from error
        if response.status_code == 428:
            continue
        if response.status_code == 429:
            interval += 5
            continue
        if response.status_code == 403:
            raise CloudError("The login request was denied in the browser.")
        if response.status_code == 410:
            break
        if response.is_error:
            raise _error(response, "Browser login")
        token = response.json().get("token")
        if not isinstance(token, str) or not token:
            raise CloudError(f"{name} approved the login but returned no token.")
        return token
    raise CloudError("The login code expired. Run cloud_login() again.")


def cloud_login(
    token: str | None = None,
    url: str | None = None,
    verify: bool = True,
    consent: bool | None = None,
    browser: bool = True,
) -> str:
    """Connect this machine to a Framework Cloud server.

    Without a token, ``cloud_login()`` opens the server's approval page in your
    browser. Sign in, or create a free account, and approve this computer; the
    token comes back here. With a token from the server's token page,
    ``cloud_login(token)`` stores that token instead.

    The token is stored per server in the system keyring (the same entry R,
    Stata, and ``fw`` use), or in a file readable only by you when no keyring
    is available. The server becomes your default.

    Args:
        token: A personal token. Omit it to approve this computer in the browser.
        url: The server. Default: ``FW_CLOUD_URL``, then your saved default,
            then https://framework.pub, which the notice names before connecting.
        verify: Check the token with the server first.
        consent: ``True`` to confirm a pasted token without a prompt (scripts,
            CI). Approving in the browser is the confirmation for browser login.
        browser: Open the approval page. ``False`` prints the link only.

    Returns:
        Where the token was stored: ``"keyring"`` or a file path.
    """
    show_messages()
    server = cloud_server(url, scope="login").url
    name = host(server)
    if token is None:
        print(consent_notice(server), file=sys.stderr)
        token = _device_login(server, browser)
        consent = True
    if len(token) < 10:
        raise CloudError("That does not look like a Framework Cloud token.")
    if consent is not True:
        print(consent_notice(server), file=sys.stderr)
        if not sys.stdin.isatty():
            raise CloudError(
                "cloud_login() needs confirmation. In a non-interactive session, call "
                "cloud_login(token, consent=True) after reviewing what connecting shares "
                f"(printed above; {server}/privacy)."
            )
        answer = input(f"Connect this machine to {name}? [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            raise CloudError("Cancelled - this machine was not connected.")

    if verify:
        me = api("/api/v1/me", token, server)
        inform(f"[ok] Token verified on {name}: {me.get('email') or me.get('project') or 'ok'}")

    override = os.environ.get("FW_TOKEN_FILE")
    if override:
        path = Path(override).expanduser()
        _write_token_file(path, token)
        stored = str(path)
        inform(f"[ok] Token saved to {path} (FW_TOKEN_FILE)")
    elif _keyring_set(keyring_service(server), token):
        stored = "keyring"
        inform(f"[ok] Token stored in your system keyring (service: {keyring_service(server)})")
    else:
        path = ensure_config_dir() / token_file_name(server)
        _write_token_file(path, token)
        stored = str(path)
        inform(f"[ok] Token saved to {path}")

    _yaml.write(ensure_config_dir() / "cloud.yml", {"server": server})
    inform(f"[ok] Default server: {server}")
    legacy = _legacy_token_file()
    if not override and is_default(server) and legacy.exists():
        legacy.unlink()
        inform(f"[ok] Removed legacy token file {legacy}")
    return stored


def _revoke(server: str, token: str) -> None:
    """Revoke a token on the server. A token the server already rejects is fine."""
    try:
        with _client() as client:
            response = client.delete(
                f"{server}/api/v1/token", headers={"Authorization": f"Bearer {token}"}
            )
        if response.status_code == 401 or not response.is_error:
            return
    except httpx.HTTPError:
        pass
    inform(
        f"The token could not be revoked on {host(server)}. "
        f"Revoke it on the tokens page: {server}/tokens"
    )


def cloud_logout(url: str | None = None) -> list[str]:
    """Revoke and remove this machine's stored token for a server. Returns what was removed.

    Each stored token is revoked on the server first. If the server cannot be reached, the
    local copy is still removed, and you can revoke the token on the server's tokens page.
    The keyring entry, the token files in Python's and R's config folders, and the file
    ``FW_TOKEN_FILE`` names are removed. For the default server, the legacy keyring entry
    and ``~/.secrets/framework/token`` are removed too. A token in ``FW_CLOUD_TOKEN`` is
    neither revoked nor removed, and stays in effect until you unset it.

    Args:
        url: The server. Default: ``FW_CLOUD_URL``, then your saved default.

    Returns:
        A description of each keyring entry and the path of each file removed. The list is
        empty when no token was stored.
    """
    show_messages()
    server = cloud_server(url).url
    removed = []
    services = [keyring_service(server)] + ([LEGACY_SERVICE] if is_default(server) else [])
    # Both folders cloud_token() reads: Python's and R's
    paths = [config_dir() / token_file_name(server), r_config_dir() / token_file_name(server)]
    if is_default(server):
        paths.append(_legacy_token_file())
    if os.environ.get("FW_TOKEN_FILE"):
        # cloud_login() writes here when it is set, and cloud_token() reads it first
        paths.insert(0, Path(os.environ["FW_TOKEN_FILE"]).expanduser())
    # Only tokens this call removes are revoked, never one in FW_CLOUD_TOKEN
    stored = [_keyring_get(service) for service in services]
    stored += [_read_token_file(path) for path in paths]
    for token in dict.fromkeys(t for t in stored if t):
        _revoke(server, token)
    for service in services:
        if _keyring_delete(service):
            removed.append(f"keyring ({service})")
    for path in paths:
        if path.exists():
            path.unlink()
            removed.append(str(path))
    if removed:
        inform(f"[ok] Removed: {', '.join(removed)}")
    else:
        inform(f"No stored token found for {host(server)}.")
    if os.environ.get("FW_CLOUD_TOKEN"):
        inform("FW_CLOUD_TOKEN is still set, so this machine stays connected until you unset it.")
    return removed


def cloud_status(url: str | None = None) -> bool:
    """Report the server in use and whether this machine is connected to it.

    The server, where that setting came from, and the account are printed. When the project
    publishes to a different server, that server is printed too.

    Args:
        url: The server. Default: ``FW_CLOUD_URL``, then your saved default.

    Returns:
        True when a token is stored and the server accepts it. False when no token is stored,
        the server is unreachable, or the token is invalid.
    """
    show_messages()
    try:
        server = cloud_server(url)
    except NoServerError as error:
        inform(str(error))
        return False
    inform(f"Server: {server.url} (from {server.source})")
    if project_token() is not None:
        try:
            project: Server | None = cloud_server(scope="project")
        except ProjectServerMissingError as error:
            inform(str(error))
            project = None
        except CloudError:
            project = None
        if project is not None and project.url != server.url:
            inform(f"This project publishes to {project.url} (from {project.source})")
    token = cloud_token(server.url)
    if token is None:
        inform(f"Not connected. {login_hint(server.url)}")
        return False
    try:
        me = api("/api/v1/me", token, server.url)
    except CloudError as error:
        inform(
            f"Token found but {host(server.url)} is unreachable or the token is invalid: {error}"
        )
        return False
    inform(f"Connected to {host(server.url)} as {me.get('email') or me.get('project')}")
    return True


def cloud_settings() -> Any:
    """Your settings document from the cloud."""
    server = cloud_server().url
    return api("/api/v1/settings", _require_token(server), server)


# Settings sync ------------------------------------------------------------------------


def _sync_paths() -> tuple[Path, Path]:
    folder = config_dir()
    return folder / "cloud-settings.yml", folder / "sync-state.yml"


def _document_hash(document: Any) -> str:
    text = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def cloud_sync(direction: str = "auto") -> int:
    """Sync your settings document with the cloud. Returns the revision.

    ``"pull"`` takes the cloud version (backing up local edits), ``"push"``
    sends your local mirror, and ``"auto"`` picks the side that changed and
    stops when both did. The mirror is ``cloud-settings.yml`` in
    ``config_dir()``.

    Args:
        direction: One of "auto", "pull", or "push". Default: "auto". With "auto", a pull
            happens when there is no local mirror or sync state yet.

    Returns:
        The settings revision after the sync.

    Raises:
        CloudError: When ``direction`` is not allowed, no token is stored, both sides changed
            under "auto", a push has no local mirror or sync state, or the server rejects a
            push.
    """
    show_messages()
    if direction not in ("auto", "pull", "push"):
        raise CloudError("direction must be auto, pull, or push")
    server = cloud_server().url
    token = _require_token(server)
    document_path, state_path = _sync_paths()
    remote = api("/api/v1/settings", token, server)
    revision = int(remote.get("revision") or 0)
    state = _yaml.read(state_path) if state_path.is_file() else None
    local = _yaml.read(document_path) if document_path.is_file() else None
    local_changed = (
        local is not None and state is not None and _document_hash(local) != state.get("hash")
    )
    remote_ahead = state is None or revision > int(state.get("revision", -1))

    if direction == "auto":
        if local is None or state is None:
            direction = "pull"
        elif local_changed and remote_ahead:
            raise CloudError(
                "Both your local mirror and the cloud changed since the last sync.\n"
                '  cloud_sync("pull") takes the cloud version and backs up your file.\n'
                '  Then copy your edits from the backup and run cloud_sync("push").'
            )
        elif local_changed:
            direction = "push"
        elif remote_ahead:
            direction = "pull"
        else:
            inform(f"[ok] Already in sync (revision {revision})")
            return revision

    if direction == "pull":
        # Without sync state, local edits can't be told apart: keep any mirror that differs
        unknown = state is None and _document_hash(local) != _document_hash(remote.get("document"))
        if local is not None and (local_changed or unknown):
            backup = document_path.with_name(
                f"{document_path.name}.backup-{datetime.now():%Y%m%d-%H%M%S}"
            )
            shutil.copy2(document_path, backup)
            inform(f"Local edits backed up to {backup}")
        ensure_config_dir()
        _yaml.write(document_path, remote.get("document"))
        _yaml.write(
            state_path, {"revision": revision, "hash": _document_hash(remote.get("document"))}
        )
        inform(f"[ok] Pulled cloud settings (revision {revision}) -> {document_path}")
        return revision

    if local is None:
        raise CloudError('Nothing to push: no local mirror. Run cloud_sync("pull") first.')
    if state is None:
        raise CloudError(
            'No sync state. Run cloud_sync("pull") first so pushes can detect conflicts.'
        )
    body = {
        "document": local,
        "base_revision": state.get("revision"),
        "client": {"device": platform.node(), "app": "framework-py", "version": _version()},
    }
    try:
        result = api("/api/v1/settings", token, server, method="PUT", body=body)
    except CloudError as error:
        raise CloudError(
            f"Push rejected: {error}\nThe cloud likely changed since your last sync. "
            'cloud_sync("pull") first.'
        ) from error
    new_revision = int(result.get("revision") or 0)
    _yaml.write(state_path, {"revision": new_revision, "hash": _document_hash(local)})
    inform(f"[ok] Pushed settings (revision {new_revision})")
    return new_revision


# The integrity ledger -----------------------------------------------------------------


def _ledger_live() -> bool:
    from framework.settings import project_dotenv

    mode = os.environ.get("FW_LEDGER", "") or project_dotenv().get("FW_LEDGER", "")
    if not mode:
        try:
            from framework.settings import settings_read

            options = settings_read().get("options") or {}
            mode = str(options.get("cloud_ledger") or "") if isinstance(options, dict) else ""
        except FrameworkError:
            mode = ""
    return mode.lower() in ("live", "on", "true")


def ledger_push_quietly(name: str, digest: str, file_path: Path | None = None) -> Any:
    """Send one digest to the project's ledger after ``data_save()``, in live mode only.

    No project token, a project that doesn't name its server, or an unreachable
    server means "local only", never a failed save. framework.db stays the record
    either way.
    """
    if not _ledger_live():
        return None
    token = project_token()
    if token is None:
        return None
    try:
        url = cloud_server(scope="project").url
    except ProjectServerMissingError as error:
        inform(f"Ledger push skipped: {error}")
        return None
    body = {
        "name": name,
        "algo": "sha256",
        "hash": digest,
        "size_bytes": file_path.stat().st_size if file_path and file_path.is_file() else None,
        # UTC with a Z, as ledger_push() sends: the server stores the clock time as UTC
        "recorded_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "client": {"device": platform.node(), "package_version": _version()},
    }
    try:
        result = api("/api/v1/ledger", token, url, method="POST", body=body)
    except CloudError as error:
        inform(f"Ledger push skipped: {error}")
        return None
    inform(f"[ok] Ledger entry #{result.get('sequence')} recorded on {host(url)}")
    return result


def _ledger_entries(name: str | None = None) -> list[dict[str, Any]]:
    token = _require_project_token()
    params = f"?{httpx.QueryParams({'name': name})}" if name else ""
    result = api(f"/api/v1/ledger{params}", token, cloud_server(scope="project").url)
    return list(result.get("entries") or [])


def ledger_push() -> dict[str, int]:
    """Send framework.db's file digests to the project's cloud ledger.

    Only names whose newest cloud entry differs are sent. Returns the counts
    pushed and already current.
    """
    show_messages()
    token = _require_project_token()
    with db.connect() as connection:
        rows = connection.execute(
            "SELECT name, hash, updated_at FROM data WHERE hash IS NOT NULL AND hash != ''"
        ).fetchall()
    if not rows:
        inform("Local ledger is empty - nothing to push.")
        return {"pushed": 0, "up_to_date": 0}
    url = cloud_server(scope="project").url
    heads: dict[str, str] = {}
    for entry in _ledger_entries():
        heads.setdefault(entry["name"], entry["hash"])

    pushed = up_to_date = 0
    for row in rows:
        if heads.get(row["name"]) == row["hash"]:
            up_to_date += 1
            continue
        body: dict[str, Any] = {
            "name": row["name"],
            "algo": "sha256",
            "hash": row["hash"],
            "client": {
                "device": platform.node(),
                "package_version": _version(),
                "source": "ledger_push",
            },
        }
        recorded = db.parse_timestamp(row["updated_at"])
        if recorded is not None:
            body["recorded_at"] = recorded.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            api("/api/v1/ledger", token, url, method="POST", body=body)
        except CloudError as error:
            inform(f"  [skip] {row['name']}: {error}")
            continue
        inform(f"  [ok] pushed {row['name']}")
        pushed += 1
    inform(f"[ok] Ledger push complete: {pushed} pushed, {up_to_date} already current.")
    return {"pushed": pushed, "up_to_date": up_to_date}


def ledger_list(name: str | None = None) -> pd.DataFrame:
    """The project's cloud ledger, newest first.

    Args:
        name: Only list entries for this catalog name. Default: every entry.

    Returns:
        A DataFrame with columns sequence, name, hash, size_bytes, and recorded_at.

    Raises:
        CloudError: When the project has no token, or the server request fails.
    """
    columns = ["sequence", "name", "hash", "size_bytes", "recorded_at"]
    rows = [{key: entry.get(key) for key in columns} for entry in _ledger_entries(name)]
    return pd.DataFrame(rows, columns=columns)


def data_verify(name: str) -> bool:
    """Check a catalog file against framework.db and, if connected, the cloud ledger.

    Returns True when every record matches. A mismatch issues a warning.

    The file's SHA-256 digest is compared with its framework.db record and, when the project
    has a token, with the newest cloud ledger entry for the name. A missing record, an
    unreachable ledger, or a name with no ledger entries is reported but does not count as a
    mismatch.

    Args:
        name: A catalog name or file path, as accepted by ``data_info()``. A relative path
            is looked for from the project root first, so the path ``data_save()`` wrote
            works from a notebook in ``notebooks/``.

    Returns:
        True when every available record matches the file, otherwise False.

    Raises:
        DataNotFoundError: When the name is not in the catalog.
        FrameworkError: When the file does not exist.
    """
    import warnings

    from framework.catalog import data_info

    show_messages()
    info = data_info(name)
    if not info.path.is_file():
        raise FrameworkError(f"File missing: {info.path}")
    digest = file_hash(info.path)
    ok = True
    inform(f"Verifying {name} ({info.path})")
    inform(f"  file sha256: {digest[:16]}...")

    # A file path finds the record saved under its catalog name, by its stored path
    from framework._paths import relative_to_root
    from framework.project import project_root

    stored = relative_to_root(info.path, project_root())
    record = db.get_data_record(name, path=stored)
    if record is not None and record.hash:
        if record.hash == digest:
            inform("  [ok] matches local framework.db record")
        else:
            inform(f"  [MISMATCH] local framework.db has {record.hash[:16]}...")
            ok = False
    else:
        inform("  (no framework.db record for this file yet)")
    ledger_name = record.name if record is not None else name

    if project_token() is not None:
        try:
            entries = _ledger_entries(ledger_name)
        except CloudError as error:
            inform(f"  (cloud ledger unreachable: {error})")
            entries = None
        if entries:
            head = entries[0]
            if head.get("hash") == digest:
                inform(
                    f"  [ok] matches cloud ledger entry #{head.get('sequence')} "
                    f"(recorded {head.get('recorded_at') or '?'})"
                )
            else:
                inform(
                    f"  [MISMATCH] cloud ledger head #{head.get('sequence')} has "
                    f"{str(head.get('hash'))[:16]}..."
                )
                ok = False
        elif entries is not None:
            inform("  (no cloud ledger entries for this name yet)")

    if ok:
        inform("[ok] Verified")
    else:
        warnings.warn(f"Integrity mismatch for '{name}'", FrameworkWarning, stacklevel=2)
    return ok


# Publishing ---------------------------------------------------------------------------


def _zip(folder: Path, target: Path) -> int:
    from framework._paths import never_published

    # Repository config and .env secrets never go out with a folder
    files = sorted(
        p for p in folder.rglob("*") if p.is_file() and not never_published(p.relative_to(folder))
    )
    if not files:
        raise CloudError(f"Nothing to bundle in {folder}")
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as bundle:
        for path in files:
            bundle.write(path, path.relative_to(folder).as_posix())
    return len(files)


def _publish_collection(
    collection: str | int,
    token: str,
    url: str,
    public: bool | None,
    share_unlisted: bool,
) -> dict[str, Any]:
    if isinstance(collection, bool) or not isinstance(collection, (str, int)):
        raise CloudError("collection must be a collection ID or slug.")
    rows = api("/api/v1/collections", token, url)["collections"]
    matches = [
        row for row in rows if str(row["id"]) == str(collection) or row["slug"] == str(collection)
    ]
    if len(matches) != 1:
        raise CloudError(f"Collection {collection!r} is missing or ambiguous in this project.")
    selected: dict[str, Any] = matches[0]
    if selected["visibility"] == "public" and public is False:
        raise CloudError("Public collections require public artifacts. Set visibility='public'.")
    if selected["visibility"] == "unlisted" and public is False and not share_unlisted:
        raise CloudError(
            "Pass share_unlisted=True to share an unlisted artifact with collection readers."
        )
    return selected


# What an artifact's embeds show, set per artifact on Framework Cloud. Settings are on by
# default, except that a DAG embeds as its drawing alone: its description, analysis,
# dagitty, and code start off. Publishing changes only the settings it names.
DISPLAY_KEYS = (
    "title",
    "description",
    "author",
    "credit",
    "details",
    "variable_tips",
    "column_summaries",
    "output",
    "links",
    "legend",
    "analysis",
    "dagitty",
    "code",
    "interactive",
    "notes",
    "ignored",
)


def display_settings(display: Mapping[str, bool] | None) -> str | None:
    """``display`` as the JSON text Framework Cloud takes, or None when it isn't given.

    Raises:
        FrameworkError: ``display`` isn't a dict of known setting names to True or False.
    """
    if display is None:
        return None
    keys = ", ".join(DISPLAY_KEYS)
    if not isinstance(display, Mapping):
        raise FrameworkError(
            f'display must be a dict of settings to True or False, such as {{"analysis": False}}. '
            f"Settings: {keys}."
        )
    unknown = [str(key) for key in display if key not in DISPLAY_KEYS]
    if unknown:
        raise FrameworkError(f"Unknown display setting: {', '.join(unknown)}. Settings: {keys}.")
    wrong = [str(key) for key, value in display.items() if not isinstance(value, bool)]
    if wrong:
        raise FrameworkError(f"display values must be True or False: {', '.join(wrong)}.")
    return json.dumps(dict(display), separators=(",", ":"))


def display_ignored(display: Mapping[str, bool] | None, where: str) -> None:
    """Say that ``display`` was left out, for a destination other than Framework Cloud."""
    if display is not None:
        inform(f"display applies on Framework Cloud only; {where} ignores it.")


def _link(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


class Published(str):
    """A published artifact's URL, with the version and the links Cloud answered.

    It is the URL string, so code that treats the result as a URL keeps working.
    ``embed_link`` is the link to share: people open it, and sites that take Framework
    embeds take it. It is None when the artifact can't be shared (private, or with a
    password). ``artifact_url`` is the owner's page for the artifact on Framework Cloud.
    Both are None when the server doesn't send them.
    """

    url: str
    version: int | None
    embed_link: str | None
    artifact_url: str | None

    def __new__(
        cls,
        url: str,
        version: int | None = None,
        embed_link: str | None = None,
        artifact_url: str | None = None,
    ) -> Published:
        published = super().__new__(cls, url)
        published.url = url
        published.version = version
        published.embed_link = embed_link
        published.artifact_url = artifact_url
        return published


def cloud_publish(
    source: Path,
    dest: str | None = None,
    self_contained: bool = True,
    slug: str | bool | None = None,
    title: str | None = None,
    include_private: bool = False,
    description: str | None = None,
    kind: str | None = None,
    password: str | None = None,
    visibility: str | None = None,
    collection: str | int | None = None,
    share_unlisted: bool = False,
    display: Mapping[str, bool] | None = None,
) -> Published:
    """Publish a file, rendered HTML folder, or notebook to the project cloud server.

    Accepts a self-contained ``.html``, an ``.html`` with a sibling
    ``<name>_files/`` folder, a render output folder, or a ``.qmd`` or ``.ipynb``. Each
    publish adds a version. A string ``slug`` names the document and leaves its
    visibility alone: a new artifact is unlisted, and an existing one keeps its setting.
    ``True`` turns the readable URL on with the derived name, and ``False`` turns it off.
    Pass ``visibility="public"`` to make an artifact public. An explicit ``visibility``
    always wins over ``True`` and ``False``. A source in a private folder needs
    confirmation, or ``include_private=True``. ``display`` changes the embed settings it
    names (see ``DISPLAY_KEYS``) and leaves the others alone.

    Prints the version, the share link (when the artifact can be shared), and the
    artifact's page for its owner. Returns the URL as a ``Published`` string, which also
    carries ``version``, ``embed_link``, and ``artifact_url``.
    """
    shown = display_settings(display)
    sources = [source]
    if source.is_dir():
        sources = sorted(p for p in source.rglob("*") if p.is_file())
    elif source.with_name(f"{source.stem}_files").is_dir():
        assets = source.with_name(f"{source.stem}_files")
        sources += sorted(p for p in assets.rglob("*") if p.is_file())
    confirm_private_upload(sources, include_private)
    token = _require_project_token()
    url = cloud_server(scope="project").url
    # An explicit visibility wins. ``readable`` is the older switch between public
    # and unlisted, sent only for slug=True or False. A string slug never sets it.
    readable = slug if isinstance(slug, bool) and visibility is None else None
    public = visibility == "public" if visibility is not None else readable
    selected = (
        None
        if collection is None
        else _publish_collection(collection, token, url, public, share_unlisted)
    )
    with tempfile.TemporaryDirectory(prefix="fw_publish_") as temp:
        stage = Path(temp)
        html: Path | None = None
        bundle: Path | None = None
        entrypoint: str | None = None
        suffix = source.suffix.lower()

        if source.is_dir():
            bundle = source
            pages = sorted(
                p.name for p in source.iterdir() if p.suffix.lower() in (".html", ".htm")
            )
            if not pages:
                raise CloudError(f"No HTML file found at the top of {source}")
            entrypoint = "index.html" if "index.html" in pages else pages[0]
        elif suffix in (".qmd", ".ipynb"):
            quarto = shutil.which("quarto")
            if quarto is None:
                raise CloudError("Rendering requires the quarto command on your PATH.")
            out = stage / "render"
            command = [
                quarto,
                "render",
                str(source.resolve()),
                "--output-dir",
                str(out),
                "--to",
                "html",
            ]
            if self_contained:
                command.append("--embed-resources")
            if subprocess.run(command, capture_output=True, check=False).returncode != 0:
                raise CloudError("Quarto render failed.")
            # A project's _quarto.yml keeps the notebook's folder under the output folder
            page = rendered_page(out, source.stem)
            if page is None:
                raise CloudError("Quarto render produced no HTML output.")
            if self_contained:
                html = page
            else:
                bundle, entrypoint = page.parent, page.name
        elif suffix in (".html", ".htm"):
            assets = source.with_name(f"{source.stem}_files")
            if assets.is_dir():
                bundle = stage / "bundle"
                bundle.mkdir()
                shutil.copy2(source, bundle / source.name)
                shutil.copytree(assets, bundle / assets.name)
                entrypoint = source.name
            else:
                html = source
        else:
            html = source

        name = slug if isinstance(slug, str) else (dest or source.stem)
        data: dict[str, str] = {"slug": re.sub(r"\.html?$", "", name)}
        if readable is not None:
            data["readable"] = "1" if readable else "0"
        for key, value in (
            ("title", title),
            ("description", description),
            ("kind", kind),
            ("password", password),
            ("visibility", visibility),
            ("display", shown),
        ):
            if value is not None:
                data[key] = value
        if bundle is not None:
            archive = stage / "bundle.zip"
            count = _zip(bundle, archive)
            inform(f"Publishing bundle ({count} files)")
            data["entrypoint"] = str(entrypoint)
            upload = ("bundle", archive, "application/zip")
        else:
            assert html is not None
            upload = (
                "file",
                html,
                mimetypes.guess_type(html.name)[0] or "application/octet-stream",
            )

        url = cloud_server(scope="project").url
        field, path, content_type = upload
        try:
            with _client() as client, path.open("rb") as handle:
                response = client.post(
                    f"{url}/api/v1/documents",
                    data=data,
                    files={field: (path.name, handle, content_type)},
                    headers={"Authorization": f"Bearer {token}"},
                )
        except httpx.HTTPError as error:
            raise CloudError(f"Could not reach {host(url)}: {error}") from error
    if response.is_error:
        raise _error(response, "Publish")
    result = response.json()
    embed_link = _link(result.get("embed_link"))
    artifact_url = _link(result.get("artifact_url"))
    # A server from before embed_link and artifact_url sends only url, so print it
    where = "." if embed_link or artifact_url else f": {result.get('url')}"
    if result.get("unchanged") and result.get("version") is not None:
        # Cloud keeps the newest version when nothing changed (code snippets)
        inform(f"Unchanged, still version {result['version']}{where}")
    elif result.get("version") is not None:
        inform(f"Published version {result['version']}{where}")
    else:
        inform(f"Published{where}")
    if embed_link is not None:
        inform(f"Share:  {embed_link}")
    if artifact_url is not None:
        inform(f"Manage: {artifact_url}")
    # The server's notice assumes an unlisted link. Say it plainly for a public
    # artifact whose owner has no handle yet.
    notice = str(result.get("notice") or "")
    public = result.get("visibility") == "public" or (
        result.get("visibility") is None and "handle" in notice
    )
    if public and not result.get("readable_url"):
        inform("Public. Set a handle in Account > Account details to get a readable URL.")
    elif notice and "handle" not in notice:
        inform(notice)
    if selected is not None:
        try:
            if not result.get("id"):
                raise CloudError("The server did not return an artifact ID.")
            api(
                f"/api/v1/collections/{selected['id']}/items",
                token,
                url,
                method="POST",
                body={"document_id": result["id"], "share_unlisted": share_unlisted},
            )
            inform(f"Added to collection: {selected['title']}")
        except Exception as error:
            warnings.warn(
                f"Artifact published at {result.get('url')}, but collection "
                f"attachment failed: {error}. Attach it from the project Outputs page; "
                "publishing again creates another version.",
                FrameworkWarning,
                stacklevel=2,
            )
    version = result.get("version")
    return Published(
        str(result.get("url")),
        version if isinstance(version, int) else None,
        embed_link,
        artifact_url,
    )


# Projects ---------------------------------------------------------------------------


def write_project_token(project_dir: Path, token: str, url: str) -> list[str]:
    """Add the project's key and server to its ``.env`` (never to the settings).

    ``FW_PROJECT_TOKEN`` and ``FW_CLOUD_URL`` are written together, so the project
    always names the server that issued its token. An empty or different
    ``FW_CLOUD_URL`` is replaced. A project that already has a token keeps it, and
    its ``.env`` is left as it is. Git is made to ignore ``.env`` first, so the
    token can't be committed. Returns the keys written.
    """
    from framework.create import keep_env_out_of_git

    env = project_dir / ".env"
    if dotenv.value(env, "FW_PROJECT_TOKEN"):
        return []
    server = normalize_url(url)
    keep_env_out_of_git(project_dir)
    written = dotenv.set_values(
        env,
        {"FW_PROJECT_TOKEN": token, "FW_CLOUD_URL": server},
        header="Framework Cloud project key and server (created by framework.new)",
    )
    if written:
        inform(f"  Wrote {' and '.join(written)} to .env")
    return written


def registration_body(
    name: str,
    type: str,
    spec: Mapping[str, Any],
    package_sets: Sequence[str] = (),
    skill_sets: Sequence[str] = (),
) -> dict[str, Any]:
    """The choices a project built offline was made from, for ``/api/v1/projects``.

    Each of Framework's five types is a structure of the same name.
    """
    ai = spec.get("ai") or {}
    body: dict[str, Any] = {
        "name": name,
        "language": "python",
        "structure": f"framework/{type}",
        "tools": dict(spec.get("tools") or {}),
        "settings": {
            "sensitive": (spec.get("security") or {}).get("sensitive") is True,
            "git": (spec.get("git") or {}).get("use_git") is not False,
            "ai": {
                "enabled": ai.get("enabled") is True,
                "assistants": dict(ai.get("assistants") or {}),
            },
        },
    }
    if package_sets:
        body["package_sets"] = [s if "/" in s else f"framework/{s}" for s in package_sets]
    if skill_sets:
        body["skill_sets"] = [s if "/" in s else f"framework/{s}" for s in skill_sets]
    return body


def register_project(
    project_dir: Path,
    name: str,
    type: str,
    spec: Mapping[str, Any] | None = None,
    package_sets: Sequence[str] = (),
    skill_sets: Sequence[str] = (),
) -> Any:
    """Register a new local project on the cloud when logged in. Never fails creation.

    The cloud records the structure, tools, sets, and settings the project
    was built from. A server without ``/api/v1/projects`` gets the older
    registration.
    """
    try:
        server = cloud_server().url
    except NoServerError:
        return None
    token = cloud_token(server)
    if token is None:
        return None
    try:
        if spec is not None:
            body = registration_body(name, type, spec, package_sets, skill_sets)
            try:
                result = api("/api/v1/projects", token, server, method="POST", body=body)
                slug, project_token = result.get("slug"), result.get("token")
            except _MissingEndpointError:
                spec = None
        if spec is None:
            body = {"name": name, "project_type": type, "language": "python"}
            result = api("/api/v1/projects", token, server, method="POST", body=body)
            slug, project_token = result["project"]["slug"], result["pull_token"]
    except CloudError as error:
        inform(f"Cloud project registration skipped: {error}")
        return None
    inform(f"[ok] Registered on {host(server)}: {slug}")
    if project_token:
        write_project_token(project_dir, str(project_token), server)
    return result


# Registering a local project ---------------------------------------------------------

_SLUG = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")


def slugify(name: str) -> str:
    """A slug from a name, as fw makes it: lowercase, each run of other characters a hyphen,
    no hyphen at either end."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def _env_tracked(root: Path) -> bool:
    if shutil.which("git") is None:
        return False
    result = subprocess.run(
        ["git", "-C", str(root), "ls-files", "--error-unmatch", ".env"],
        capture_output=True,
        check=False,
    )
    return result.returncode == 0


def _register_body(
    spec_json: str, name: str, slug: str, description: str | None, adopted: bool
) -> str:
    """The JSON body of ``POST /api/v1/projects``: the spec as it is on disk (so empty
    maps stay ``{}``), then name, slug, description (when given), and adopted (when true)."""
    fields: dict[str, Any] = {"name": name, "slug": slug}
    if description:
        fields["description"] = description
    if adopted:
        fields["adopted"] = True
    rest = json.dumps(fields, ensure_ascii=False)
    return '{"spec":' + spec_json.strip() + "," + rest[1:]


def _post_text(path: str, token: str, url: str, body: str) -> httpx.Response:
    """A POST with a JSON body given as text. Error statuses are returned, not raised, so
    the caller can read validation errors by field."""
    try:
        with _client() as client:
            return client.post(
                f"{url}{path}",
                content=body.encode("utf-8"),
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            )
    except httpx.HTTPError as error:
        raise CloudOfflineError(f"Could not reach {host(url)}: {error}") from error


def _field_problem(response: httpx.Response, field: str) -> str | None:
    """The server's first validation error for ``field``, or None when the response
    isn't a 422 about it."""
    if response.status_code != 422:
        return None
    try:
        errors = response.json().get("errors")
    except Exception:
        return None
    problems = errors.get(field) if isinstance(errors, dict) else None
    if isinstance(problems, list) and problems:
        return str(problems[0])
    return str(problems) if isinstance(problems, str) else None


def _ask_yes(question: str) -> bool:
    if not sys.stdin.isatty():
        return False
    return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")


def flatten_versions(
    artifact: str, *, project: str | None = None, confirm: bool | None = None
) -> str | None:
    """Keep only an artifact's newest version on Framework Cloud, as version 1.

    ::

        fw.flatten_versions("education-health")
        fw.flatten_versions("fig-1", project="study", confirm=True)  # in a script

    Older versions and their files are deleted for good, the Trash included. Links and
    embeds of old versions go to the latest, and collection and report pins move to
    version 1. The next publish continues after the highest old number. Every kind
    flattens. An external publication is refused.

    A project token (``FW_PROJECT_TOKEN``, or the project's ``.env``) flattens the
    project's own artifacts. Otherwise the account token from ``cloud_login()`` is used.

    Args:
        artifact: The artifact's slug.
        project: The project's slug, when several of your projects have an artifact with
            this slug. Not needed with a project token.
        confirm: True flattens without asking; False cancels. None asks in a console,
            where the default answer is No.

    Returns:
        The artifact's page on Framework Cloud, or None when cancelled.

    Raises:
        FrameworkError: Without a console and without ``confirm=True``.
        CloudError: No artifact has the slug, several projects do and ``project`` is not
            given, or the server refused.
    """
    if not isinstance(artifact, str) or not artifact.strip():
        raise FrameworkError("artifact must be an artifact's slug.")
    artifact = artifact.strip()
    token = project_token()
    if token is not None:
        url = cloud_server(scope="project").url
    else:
        url = cloud_server().url
        token = _require_token(url)
    question = (
        f'Flatten "{artifact}" on {host(url)}? Older versions and their files are deleted for good.'
    )
    if confirm is None:
        if not sys.stdin.isatty():
            raise FrameworkError(
                "flatten_versions() deletes older versions for good, so it asks first. "
                "Without a console, pass confirm=True."
            )
        confirm = input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    if not confirm:
        inform("Nothing changed.")
        return None
    params = {"project": project} if project else None
    path = quote(artifact, safe="")
    try:
        with _client() as client:
            response = client.post(
                f"{url}/api/v1/artifacts/{path}/flatten",
                params=params,
                headers={"Authorization": f"Bearer {token}"},
            )
    except httpx.HTTPError as error:
        raise CloudOfflineError(f"Could not reach {host(url)}: {error}") from error
    if response.status_code == 404:
        where = f' in project "{project}"' if project else ""
        raise CloudError(f'No artifact "{artifact}"{where} on {host(url)}.')
    if response.status_code == 409:
        conflict = _error(response, "Flatten")
        raise CloudError(f"{conflict} Pass project= to name the project.") from None
    if response.is_error:
        raise _error(response, "Flatten")
    result = response.json()
    removed = int(result.get("removed") or 0)
    older = "1 older version" if removed == 1 else f"{removed} older versions"
    inform(f"Flattened {result.get('artifact') or artifact} to version 1; removed {older}.")
    artifact_url = _link(result.get("artifact_url"))
    if artifact_url is not None:
        inform(f"Manage: {artifact_url}")
    return artifact_url


def _slug_taken(root: Path, slug: str, problem: str, token: str, url: str) -> dict[str, Any]:
    """A slug the server refused. One of your own projects gets the offer to link to it
    instead (``fw project link --from``); one held by a project in the Trash, or a slug
    refused for another reason, is an error."""
    where = host(url)
    if "deleted" in problem:
        raise CloudError(
            f"{slug} is the slug of a project in your Trash on {where}, so it can't be used "
            f"again. Restore that project and run fw project link --from {slug}, or pass "
            "slug= with another name."
        )
    if "already have" not in problem:
        raise CloudError(f"{where} refused the slug {slug}: {problem}")
    if _ask_yes(f"You already have a project {slug} on {where}. Link this folder to it instead?"):
        minted = api(
            f"/api/v1/projects/{slug}/pull-tokens",
            token,
            url,
            method="POST",
            body={"name": f"framework-py on {platform.node() or 'this computer'}"},
        )
        write_project_token(root, str(minted["token"]), str(minted.get("url") or url))
        inform("To send this folder's spec to it, run: fw project push-spec")
        return {
            "slug": slug,
            "url": None,
            "type": None,
            "adopted": None,
            "created": False,
            "linked": True,
            "spec_changed": False,
        }
    raise CloudError(
        f"You already have a project {slug} on {where}. To link this folder to it, run fw "
        f"project link --from {slug}. To create a new project, pass slug= with another name."
    )


def cloud_register(
    path: str | Path = ".",
    name: str | None = None,
    slug: str | None = None,
    description: str | None = None,
    dry_run: bool = False,
    include_private: bool = False,
) -> dict[str, Any]:
    """Register a local project on Framework Cloud and link it.

    Creates the Cloud project for a folder that is already a Framework
    project (one you adopted with ``adopt()`` or brought up to date with
    ``upgrade()``) and links the folder to it, in one step:

    1. Sends ``.framework/spec.json`` as it is, with the name, slug, and
       description, in one request (``POST /api/v1/projects``). Framework
       Cloud stores the spec as the project's only layer, so the Cloud
       project has exactly this folder's name, type, language, folders, and
       tools, and none of your defaults. An adopted project is marked as
       adopted.
    2. Writes the project token and server to ``.env`` (``FW_PROJECT_TOKEN``,
       ``FW_CLOUD_URL``), making sure git ignores ``.env`` first. An empty or
       different ``FW_CLOUD_URL`` is replaced with the server that issued the token.

    A project that already has a token in ``.env`` is left as it is. When you
    already have a project with the slug, an interactive session offers to
    link this folder to that project instead, and nothing is created. A slug
    held by a project in your Trash cannot be reused. A self-hosted server from
    before the spec API builds the project from your defaults; the spec is
    then sent separately (``PUT /api/v1/project/spec``). This is
    ``fw project link --create``.

    Args:
        path: The project folder.
        name: The Cloud project's name. Default: the spec's name, then the folder's name.
        slug: The project's slug. Default: made from the name (lowercase letters, digits,
            and hyphens).
        description: An optional description.
        dry_run: Print the request without sending it.
        include_private: A project whose path has a folder named ``private`` (or
            ``..._private``) asks first in an interactive session and stops otherwise;
            True registers it anyway.

    Returns:
        ``slug``, ``url``, ``type``, ``adopted``, ``created``, ``linked``, and
        ``spec_changed``; with ``dry_run``, the request body.

    Raises:
        FrameworkError: When the folder is not a Framework project or has no
            ``.framework/spec.json``, when git tracks ``.env``, or when the project is in
            a private folder.
        CloudError: When you are not logged in, or the server refuses the project.
    """
    from framework._private import _SYSTEM_PREFIX, is_private_folder_name
    from framework.project import settings_files

    show_messages()
    root = Path(path).expanduser().resolve()
    if not root.is_dir() or not settings_files(root):
        raise FrameworkError(f"Not a Framework project: {root}. Run framework.adopt() first.")
    if dotenv.read(root / ".env").get("FW_PROJECT_TOKEN"):
        inform(
            "This project is already linked: .env has FW_PROJECT_TOKEN. Nothing changed. "
            "To send its spec, run: fw project push-spec"
        )
        return {
            "slug": None,
            "url": None,
            "type": None,
            "adopted": None,
            "created": False,
            "linked": True,
            "spec_changed": False,
        }
    spec_path = root / ".framework" / "spec.json"
    if not spec_path.is_file():
        raise FrameworkError(
            "This project has no .framework/spec.json, which Framework Cloud is made from. "
            f'Run framework.upgrade("{path}", dry_run=False) (python -m framework upgrade '
            "--apply) first, then cloud_register() again."
        )
    spec_json = spec_path.read_text(encoding="utf-8")
    try:
        spec = json.loads(spec_json)
    except json.JSONDecodeError as error:
        raise FrameworkError(f".framework/spec.json is not valid JSON: {error}") from error
    if not isinstance(spec, dict):
        raise FrameworkError(".framework/spec.json is not a JSON object.")
    # Framework Cloud refuses a spec that doesn't match spec.v1; say so here, with the
    # fix, before anything is sent
    from framework._spec_schema import problems

    found = problems(spec)
    if found:
        fix = (
            f'framework.upgrade("{path}", dry_run=False) (python -m framework upgrade --apply)'
            if spec.get("language") in (None, "python")
            else f"the {spec.get('language')} package's upgrade() (or fw project upgrade)"
        )
        raise FrameworkError(
            ".framework/spec.json doesn't match spec.v1, so Framework Cloud would refuse it: "
            + "; ".join(found[:5])
            + f". Run {fix} to rewrite it, then cloud_register() again."
        )
    if _env_tracked(root):
        raise FrameworkError(
            f"git tracks {root / '.env'}, so the project token would be committed. Run "
            "`git rm --cached .env`, then cloud_register() again."
        )
    shown_path = root.as_posix()
    if shown_path.startswith(_SYSTEM_PREFIX):
        shown_path = shown_path[len(_SYSTEM_PREFIX) - 1 :]
    inside_private = any(is_private_folder_name(p) for p in shown_path.split("/"))
    question = f"{root} is inside a private folder. Register it on Framework Cloud anyway?"
    if inside_private and not include_private and not _ask_yes(question):
        raise FrameworkError(
            "This project is inside a private folder, so it was not registered. Pass "
            "include_private=True to register it anyway."
        )

    name = name or str(spec.get("name") or "") or root.name
    slug = slug or slugify(name)
    if not _SLUG.match(slug):
        raise FrameworkError(
            f'"{slug}" cannot be a slug: use lowercase letters, digits, and hyphens, as in '
            'slug="old-study".'
        )
    source = spec.get("source")
    adopted = isinstance(source, dict) and source.get("adopted") is True
    body = _register_body(spec_json, name, slug, description, adopted)
    server = cloud_server().url
    where = host(server)
    if dry_run:
        shown = json.loads(body)
        shown["spec"] = "<.framework/spec.json>"
        print(f"Framework Cloud request for {name} (dry run: nothing sent):", file=sys.stderr)
        print(f"\nPOST {server}/api/v1/projects", file=sys.stderr)
        print(json.dumps(shown, indent=2, ensure_ascii=False), file=sys.stderr)
        print("\nThen FW_PROJECT_TOKEN and FW_CLOUD_URL go into .env.", file=sys.stderr)
        result: dict[str, Any] = json.loads(body)
        return result

    token = _require_token(server)
    response = _post_text("/api/v1/projects", token, server, body)
    problem = _field_problem(response, "slug")
    if problem is not None:
        return _slug_taken(root, slug, problem, token, server)
    if response.is_error:
        raise _error(response, "Creating the project")
    created = response.json()
    if not isinstance(created, dict) or not created.get("slug") or not created.get("token"):
        raise CloudError("The server returned an unexpected project.")
    inform(f"Created {created['slug']} on {where}: {created.get('url')}")
    # A server from before the spec API ignores the spec and slug, builds the project from
    # the user's defaults, and reports no type. The spec is then sent separately.
    stored = bool(created.get("type"))
    if not stored:
        warnings.warn(
            f"{where} is older than the spec API, so it made the project from your defaults "
            f"at {created['slug']}. The spec is sent next; the project's layers stay your "
            "defaults until the server is updated.",
            FrameworkWarning,
            stacklevel=2,
        )
    try:
        write_project_token(root, str(created["token"]), server)
    except Exception as error:
        raise FrameworkError(
            f"Created {created['slug']} on {where}, but linking this folder failed: {error}. "
            f"To finish, run: fw project link --from {created['slug']}"
        ) from error
    if not stored:
        try:
            api(
                "/api/v1/project/spec",
                str(created["token"]),
                server,
                method="PUT",
                body={"spec": spec},
            )
            inform("Sent .framework/spec.json.")
        except CloudError as error:
            raise CloudError(
                f"Created {created['slug']} on {where} and linked this folder, but sending the "
                f"spec failed: {error}. Run: fw project push-spec"
            ) from error
    return {
        "slug": created["slug"],
        "url": created.get("url"),
        "type": created.get("type"),
        "adopted": created.get("adopted") is True,
        "created": True,
        "linked": True,
        "spec_changed": True,
    }


def fetch_layers(key: str, url: str | None = None) -> tuple[dict[str, Any], str]:
    """A project's layers file from the cloud, by its project token."""
    envelope, server, _ = pull_project(key, url)
    return envelope, server


def pull_project(key: str, url: str | None = None) -> tuple[dict[str, Any], str, str | None]:
    """A project's layers file, its server, and the owner's Projects folder, by project token.

    The Projects folder is the ``Framework-Projects-Dir`` header, percent-encoded
    UTF-8, or None when the server doesn't send it.
    """
    server = cloud_server(url).url
    inform(f"Fetching this project's definition from {server} (what is shared: {server}/privacy)")
    response = _request("/api/v1/projects/pull", key, server)
    envelope = response.json()
    if not isinstance(envelope, dict):
        raise CloudError("The server returned an unexpected project definition.")
    return envelope, server, header_projects_dir(response.headers.get("Framework-Projects-Dir"))


def header_projects_dir(value: str | None) -> str | None:
    """A Framework-Projects-Dir header value, decoded, or None when absent or blank."""
    if not value:
        return None
    decoded = unquote(value, encoding="utf-8", errors="replace").strip()
    return decoded or None
