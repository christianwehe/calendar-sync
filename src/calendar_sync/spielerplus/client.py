"""Session-based client for SpielerPlus (spielerplus.de).

SpielerPlus does not offer a public API. This client drives the same
server-rendered web flow a browser would: log in with a CSRF-protected
form, optionally switch between profiles/teams sharing one login, and
scrape the "Events" page. See ``parser.py`` for the HTML parsing itself.
"""

from __future__ import annotations

import logging
from datetime import date

from curl_cffi import requests as curl_requests

from . import parser
from .exceptions import AuthenticationError, ParseError, SpielerPlusError
from .models import Attendance, SpielerPlusEvent, Team, TeamMember

logger = logging.getLogger(__name__)

BASE_URL = "https://www.spielerplus.de"
EVENTS_URL = f"{BASE_URL}/events"
MORE_EVENTS_URL = f"{BASE_URL}/events/ajaxgetevents"
LOGIN_URL = f"{BASE_URL}/site/login"
SWITCH_USER_URL = f"{BASE_URL}/site/switch-user"
PARTICIPATION_URL = f"{BASE_URL}/events/ajax-participation-form"
MEMBERS_URL = f"{BASE_URL}/team"
PROFILE_URL = f"{BASE_URL}/user/view"
EVENT_PARTICIPATION_URL = f"{BASE_URL}/events/ajaxgetparticipation"

_PARTICIPATION_VALUE = {
    Attendance.ACCEPTED: "1",
    Attendance.UNSURE: "2",
    Attendance.DECLINED: "0",
}

# Upper bound on "load more" requests per get_events() call, as a guard
# against looping forever should the endpoint ever stop reporting an
# empty batch. SpielerPlus serves 5 events per batch.
_MAX_EVENT_BATCHES = 100

# spielerplus.de sits behind Cloudflare, which blocks clients whose TLS
# fingerprint is not a browser's (a bare 403) -- even with a browser
# User-Agent. The default session therefore uses curl_cffi, which
# impersonates a current Chrome's TLS/HTTP2 fingerprint and headers.
_IMPERSONATE = "chrome"

# Only applied to a caller-injected session (e.g. a plain
# ``requests.Session`` in tests); the impersonating session sets its own.
_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
}


class SpielerPlusClient:
    """A logged-in session against spielerplus.de.

    Not thread-safe; each instance owns one HTTP session (and
    therefore one authenticated identity / active profile).
    """

    def __init__(self, session=None, timeout: float = 30.0):
        if session is None:
            session = curl_requests.Session(impersonate=_IMPERSONATE)
            # The parser expects the German UI.
            session.headers["Accept-Language"] = _DEFAULT_HEADERS["Accept-Language"]
        else:
            # requests.Session() pre-populates its own "python-requests"
            # User-Agent, so these must overwrite (update), not setdefault.
            session.headers.update(_DEFAULT_HEADERS)
        self._session = session
        self._timeout = timeout
        self._logged_in = False
        self.teams: list[Team] = []

    def login(self, email: str, password: str) -> None:
        """Authenticate the session. Safe to call once per client instance."""
        response = self._get(EVENTS_URL)
        if not parser.requires_login(response.text):
            self._logged_in = True
            return

        csrf_token = parser.extract_csrf_token(response.text)
        response = self._post(
            LOGIN_URL,
            data={
                "_csrf": csrf_token,
                "username": email,
                "password": password,
            },
        )

        if parser.requires_login(response.text):
            raise AuthenticationError("login rejected: still on the login page")
        if parser.is_team_selection_page(response.text):
            self.teams = parser.parse_teams(response.text)
        elif not parser.is_events_page(response.text):
            raise SpielerPlusError(
                f"unexpected page after login: {parser.page_title(response.text)!r}"
            )

        self._logged_in = True

    def switch_user(self, user_id: str) -> None:
        """Switch the active profile/team for logins that manage several
        (e.g. a shared family login with one SpielerPlus "user" per
        child/team). No-op for accounts with a single profile."""
        self._require_login()
        self._get(SWITCH_USER_URL, params={"id": user_id})

    def get_events(self) -> list[SpielerPlusEvent]:
        """Fetch and parse all upcoming events of the current user.

        The "Events" page itself only renders the next few events; the
        rest are loaded in batches via the same AJAX endpoint behind the
        page's "Mehr Termine laden" button, until an empty batch
        signals the end of the list.
        """
        self._require_login()
        response = self._get(EVENTS_URL)
        if not parser.is_events_page(response.text):
            raise ParseError(
                f"expected the events page, got {parser.page_title(response.text)!r}"
            )
        events = parser.parse_events(response.text)

        offset = len(events)
        for _ in range(_MAX_EVENT_BATCHES):
            batch, count = self._get_more_events(offset)
            if count == 0:
                break
            events.extend(batch)
            offset += count
        else:
            logger.warning(
                "stopped loading events after %d batches; the list may be incomplete",
                _MAX_EVENT_BATCHES,
            )

        # Batches are offset-based, so an event added or removed between
        # requests can shift one into two batches.
        unique = {event.uid: event for event in events}
        return list(unique.values())

    def _get_more_events(self, offset: int) -> tuple[list[SpielerPlusEvent], int]:
        """Fetch the batch of events following the first ``offset`` ones.

        Returns the parsed events and the server-reported batch size,
        which is what the next offset has to advance by.
        """
        response = self._post(MORE_EVENTS_URL, data={"offset": offset})
        try:
            payload = response.json()
            html, count = payload["html"], int(payload["count"])
        except (ValueError, KeyError, TypeError) as exc:
            raise ParseError(f"unexpected response when loading more events: {exc}") from exc
        return parser.parse_events(html), count

    def get_members(self, with_birthdays: bool = False) -> list[TeamMember]:
        """Fetch the current team's members along with their roles.

        ``with_birthdays`` additionally fetches every member's profile
        page — one request each — to fill in
        :attr:`TeamMember.birthday`, which the member list itself does
        not carry.
        """
        self._require_login()
        response = self._get(MEMBERS_URL)
        members = parser.parse_members(response.text)
        if not with_birthdays:
            return members
        return [
            TeamMember(
                id=member.id,
                name=member.name,
                roles=member.roles,
                birthday=self.get_birthday(member.id),
            )
            for member in members
        ]

    def get_birthday(self, user_id: str) -> date | None:
        """Fetch a member's birthday from their profile, if one is set."""
        self._require_login()
        response = self._get(PROFILE_URL, params={"id": user_id})
        return parser.parse_birthday(response.text)

    def get_participation(self, event: SpielerPlusEvent) -> dict[str, Attendance]:
        """Fetch every squad member's response to ``event``.

        Returns a mapping of SpielerPlus user id to status, covering
        members who have not answered yet as well.
        """
        self._require_login()
        response = self._post(
            EVENT_PARTICIPATION_URL,
            data={"eventid": event.id, "eventtype": event.event_type},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        try:
            html = response.json()["html"]
        except (ValueError, KeyError, TypeError) as exc:
            raise ParseError(f"unexpected response when loading participation: {exc}") from exc
        return parser.parse_participation(html)

    def set_attendance(
        self,
        event: SpielerPlusEvent,
        attendance: Attendance,
        user_id: str,
        reason: str = "-",
    ) -> None:
        """Submit an attendance response for ``event``.

        ``user_id`` identifies the profile the response is submitted for,
        matching the argument accepted by :meth:`switch_user`.
        """
        self._require_login()
        if attendance not in _PARTICIPATION_VALUE:
            raise ValueError(f"cannot submit attendance {attendance!r}")

        response = self._post(
            PARTICIPATION_URL,
            data={
                "Participation[participation]": _PARTICIPATION_VALUE[attendance],
                "Participation[reason]": reason,
                "Participation[type]": event.event_type,
                "Participation[typeid]": event.id,
                "Participation[user_id]": user_id,
            },
        )
        if response.status_code != 200:
            raise SpielerPlusError(
                f"attendance update failed with status {response.status_code}"
            )

    def _require_login(self) -> None:
        if not self._logged_in:
            raise AuthenticationError("call login() before using the client")

    @staticmethod
    def _check(response) -> None:
        if response.status_code >= 400:
            logger.error(
                "%s %s -> %d (server=%s, cf-mitigated=%s); body starts: %.300r",
                getattr(response.request, "method", "?"),
                response.url,
                response.status_code,
                response.headers.get("server"),
                response.headers.get("cf-mitigated"),
                response.text,
            )
        response.raise_for_status()

    def _get(self, url: str, **kwargs) :
        logger.debug("GET %s", url)
        response = self._session.get(url, timeout=self._timeout, **kwargs)
        self._check(response)
        return response

    def _post(self, url: str, **kwargs) :
        logger.debug("POST %s", url)
        response = self._session.post(url, timeout=self._timeout, **kwargs)
        self._check(response)
        return response
