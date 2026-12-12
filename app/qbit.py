"""Minimal qBittorrent Web API client for media-agent.

Listing finished torrents is read-only. Deleting a torrent record requires an
explicit confirmation at the call site and never requests file deletion.
"""

from pathlib import Path
import logging
import re
import time


import requests


log = logging.getLogger("media-agent.qbit")

# Only states representing completed, stable payloads. A torrent can be
# reported under the API's 'completed' filter while checking or moving files.
READY_STATES = frozenset(
    {
        "uploading",
        "stalledUP",
        "queuedUP",
        "forcedUP",
        "pausedUP",  # Older qBittorrent versions
        "stoppedUP",  # Newer qBittorrent versions
    }
)

HASH_PATTERN = re.compile(r"^[a-fA-F0-9]{40}$")


class Qbit:
    def __init__(self, url, username, password):
        self.url = url.rstrip("/")
        self.session = requests.Session()
        self.credentials = {"username": username, "password": password}
        self.login()

    def login(self):
        self.session.cookies.clear()
        # Match Host for CSRF checks when the WebUI has protection enabled.
        self.session.headers["Referer"] = self.url + "/"
        self.session.headers["Origin"] = self.url
        response = self.session.post(
            self.url + "/api/v2/auth/login",
            data=self.credentials, allow_redirects=False,
            timeout=15,
        )
        response.raise_for_status()

        if not (
            (response.status_code == 200 and response.text.strip() == "Ok.")
            or response.status_code == 204
        ):
            raise RuntimeError(f"qBittorrent login failed: HTTP {response.status_code}")

    def request(self, method, url, *, retry_auth=None, **kwargs):
        """Call the WebAPI.

        403 usually means the session cookie expired. GET calls always re-auth
        and retry once. Destructive POSTs (torrent delete) must not retry: the
        first attempt may have succeeded. Idempotent POSTs such as setLocation
        pass retry_auth=True so a stale session mid-relocate can recover.
        """
        if retry_auth is None:
            retry_auth = method == "GET"
        for attempt in range(2):
            response = self.session.request(method, url, allow_redirects=False, **kwargs)
            if response.status_code == 403 and attempt == 0:
                self.login()
                if not retry_auth:
                    # Reconcile before any new removal attempt.
                    self._raise_for_status(response)
                continue
            self._raise_for_status(response)
            if response.status_code not in (200, 204):
                raise RuntimeError(
                    f"Unexpected qBittorrent response: HTTP {response.status_code}"
                    + (f" ({response.text.strip()[:200]})" if response.text.strip() else "")
                )
            return response

    @staticmethod
    def _raise_for_status(response):
        try:
            response.raise_for_status()
        except requests.HTTPError as exc:
            detail = (response.text or "").strip()
            if detail:
                raise requests.HTTPError(
                    f"{exc} [{detail[:300]}]", response=response,
                ) from None
            raise

    def check_shared_paths(self, torrent_hash, paths):
        # A different torrent, including one still downloading, may share media.
        rows = self.request("GET", self.url + "/api/v2/torrents/info", timeout=30).json()
        if not isinstance(rows, list):
            raise ValueError("Invalid torrent inventory")
        for row in rows:
            if row["hash"].lower() == torrent_hash.lower():
                continue
            base = Path(row["save_path"])
            if not base.is_absolute():
                raise ValueError("Invalid torrent save path")
            if not any(path.is_relative_to(base) for path in paths):
                continue
            if any((base / entry["name"]).resolve() in paths for entry in self.files(row["hash"])):
                raise ValueError("Another torrent references a file in this retirement")

    def lookup(self, torrent_hash):
        self._check_hash(torrent_hash)
        rows = self.request("GET", self.url + "/api/v2/torrents/info",
                            params={"hashes": torrent_hash}, timeout=30).json()
        if rows == []:
            return None
        if not isinstance(rows, list) or len(rows) != 1 or rows[0]["hash"].lower() != torrent_hash.lower():
            raise RuntimeError("Unexpected qBittorrent hash lookup")
        return rows[0]

    def completed(self):
        """Return completed, stable torrents for inspection.

        This is NOT a permission to convert or retire a torrent. In particular,
        a periodically updated torrent cannot be identified reliably from its
        completion state alone; that policy belongs in the processing layer.
        """
        response = self.request("GET",
            self.url + "/api/v2/torrents/info",
            params={"filter": "completed"},
            timeout=30,
        )
        response.raise_for_status()
        torrents = response.json()
        if not isinstance(torrents, list):
            raise RuntimeError("Unexpected qBittorrent torrent-list response")
        return [
            torrent
            for torrent in torrents
            if isinstance(torrent, dict)
            and torrent.get("state") in READY_STATES
            and torrent.get("progress") == 1
            and torrent.get("amount_left") == 0
        ]

    def files(self, torrent_hash):
        self._check_hash(torrent_hash)
        response = self.request("GET",
            self.url + "/api/v2/torrents/files",
            params={"hash": torrent_hash},
            timeout=30,
        )
        response.raise_for_status()
        files = response.json()
        if not isinstance(files, list):
            raise RuntimeError("Unexpected qBittorrent files response")
        return files

    @staticmethod
    def _check_hash(torrent_hash):
        if not isinstance(torrent_hash, str) or not HASH_PATTERN.fullmatch(
            torrent_hash
        ):
            raise ValueError("Invalid torrent hash")

    def remove_record_only(self, torrent_hash, *, confirmed=False):
        """Remove a torrent record, NEVER its data, after external validation.

        This function must not be called during observation-only deployment.
        An operator/transaction coordinator must explicitly confirm completion
        of all required processing and safe recovery before setting confirmed.
        """
        self._check_hash(torrent_hash)
        if not confirmed:
            raise PermissionError("Torrent removal requires explicit confirmation")
        response = self.request(
            "POST",
            self.url + "/api/v2/torrents/delete",
            data={"hashes": torrent_hash, "deleteFiles": "false"},
            timeout=30,
            retry_auth=False,
        )
        if response.text.strip() not in ("", "Ok."):
            raise RuntimeError("qBittorrent rejected torrent record removal")

    def stop(self, torrent_hash, *, confirmed=False):
        """Stop (pause) a torrent. qBittorrent 5.x renamed pause → stop."""
        self._check_hash(torrent_hash)
        if not confirmed:
            raise PermissionError("Torrent stop requires explicit confirmation")
        response = self.request(
            "POST",
            self.url + "/api/v2/torrents/stop",
            data={"hashes": torrent_hash},
            timeout=30,
            retry_auth=True,
        )
        if response.text.strip() not in ("", "Ok."):
            raise RuntimeError("qBittorrent rejected torrent stop")

    def start(self, torrent_hash, *, confirmed=False):
        """Start (resume) a torrent. qBittorrent 5.x renamed resume → start."""
        self._check_hash(torrent_hash)
        if not confirmed:
            raise PermissionError("Torrent start requires explicit confirmation")
        response = self.request(
            "POST",
            self.url + "/api/v2/torrents/start",
            data={"hashes": torrent_hash},
            timeout=30,
            retry_auth=True,
        )
        if response.text.strip() not in ("", "Ok."):
            raise RuntimeError("qBittorrent rejected torrent start")

    def set_location(
        self, torrent_hash, location, *, confirmed=False, settle_seconds=90,
    ):
        """Move a torrent's save path after external validation.

        Confirmation is required at the call site. qBittorrent applies
        setLocation asynchronously (storage move); poll until save_path matches
        or settle_seconds elapses.

        Relocating many originals can outlive the WebUI session cookie. Refresh
        auth first and allow one 403 retry: setLocation is idempotent.
        """
        self._check_hash(torrent_hash)
        if not confirmed:
            raise PermissionError("Torrent relocation requires explicit confirmation")
        location = str(Path(location))
        expected = Path(location).resolve()
        if not Path(location).is_absolute():
            raise ValueError("Torrent location must be absolute")
        self.login()
        response = self.request(
            "POST",
            self.url + "/api/v2/torrents/setLocation",
            data={"hashes": torrent_hash, "location": location},
            timeout=30,
            retry_auth=True,
        )
        if response.text.strip() not in ("", "Ok."):
            raise RuntimeError(
                "qBittorrent rejected torrent relocation: "
                + response.text.strip()[:200]
            )
        deadline = time.monotonic() + max(0, settle_seconds)
        # Large packs can stay in checking after the storage move. Keep waiting
        # past the save_path deadline while qBittorrent is still moving or checking.
        check_deadline = time.monotonic() + max(settle_seconds, 600)
        delay = 0.5
        last = None
        settling = frozenset({"moving", "checkingUP", "checkingDL", "checkingResumeData", "allocating"})
        while True:
            last = self.lookup(torrent_hash)
            if last is None:
                raise RuntimeError("Torrent missing after setLocation")
            current = Path(last["save_path"]).resolve()
            state = last.get("state")
            if current == expected and state not in settling:
                return last
            if current == expected and state in settling and time.monotonic() >= check_deadline:
                if state == "moving":
                    break
                return last
            if current != expected and time.monotonic() >= deadline:
                break
            log.info(
                "setLocation waiting hash=%s state=%s save_path=%s want=%s",
                torrent_hash,
                state,
                last.get("save_path"),
                location,
            )
            time.sleep(delay)
            delay = min(delay * 1.5, 5.0)
        raise RuntimeError(
            f"Torrent save_path not updated: {last.get('save_path')} != {location} "
            f"(state={last.get('state')} progress={last.get('progress')})"
        )

    def recheck(self, torrent_hash, *, confirmed=False):
        """Ask qBittorrent to recheck a torrent after its files are in place."""
        self._check_hash(torrent_hash)
        if not confirmed:
            raise PermissionError("Torrent recheck requires explicit confirmation")
        response = self.request(
            "POST",
            self.url + "/api/v2/torrents/recheck",
            data={"hashes": torrent_hash},
            timeout=30,
            retry_auth=True,
        )
        if response.text.strip() not in ("", "Ok."):
            raise RuntimeError("qBittorrent rejected torrent recheck")

    def torrents(self):
        """Return the full torrent inventory."""
        response = self.request(
            "GET",
            self.url + "/api/v2/torrents/info",
            timeout=30,
        )
        rows = response.json()
        if not isinstance(rows, list):
            raise RuntimeError("Unexpected qBittorrent torrent-list response")
        return rows
