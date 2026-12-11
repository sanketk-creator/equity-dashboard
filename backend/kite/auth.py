"""
Kite Connect sessions: getting a token every morning and never showing it.

Kite access tokens expire at 06:00 the next day -- a SEBI requirement, not a
Zerodha setting -- so there is no long-lived token like Dhan's. Every trading
day needs a fresh login before 09:15. Two ways to get one, in order of
preference:

1. **Automated** (`login_automated`). Replays the browser login: user id and
   password, then the TOTP code, then the redirect that carries a
   `request_token`, then the official `/session/token` exchange. This is the
   flow everyone automating Kite uses; it is not an officially supported API
   and Zerodha could change the pages at any time, which is exactly why the
   manual path below exists.

2. **Manual**. You open the Kite login URL yourself, log in, and the browser
   lands on `https://127.0.0.1/?request_token=XXXX&status=success`. Paste that
   request_token into the dashboard's Settings page; the exchange for an
   access token happens here, server-side, with the API secret that never
   leaves the environment. (Pasting a ready access token also works.)

Whichever way the token arrives it is cached on the mounted disk with the date
it was issued, so a restart during the session does not need another login.

What this module never does: log a secret, return a full token to the browser,
write a credential anywhere but the token cache, or guess.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx

from .. import config
from .totp import seconds_remaining, secret_looks_valid, totp_now

log = logging.getLogger("equity.kite.auth")


def now_ist() -> datetime:
    return datetime.now(config.IST)


def token_expiry_for(d: date) -> datetime:
    """A Kite token obtained on day `d` dies at 06:00 IST the next morning."""
    return datetime.combine(d + timedelta(days=1), dtime(6, 0), tzinfo=config.IST)


class KiteAuthError(Exception):
    """Login or token exchange failed. The message is safe to show."""


def masked(token: str | None) -> str | None:
    if not token:
        return None
    if len(token) <= 8:
        return "*" * len(token)
    return f"{token[:4]}{'*' * (len(token) - 8)}{token[-4:]}"


@dataclass
class TokenState:
    access_token: str | None = None
    issued_on: date | None = None
    source: str | None = None          # automated | request_token | pasted | cache
    user_id: str | None = None
    last_error: str | None = None
    last_attempt: str | None = None    # ISO time of the last login attempt
    attempts_today: int = 0
    history: list[dict] = field(default_factory=list)   # recent events, no secrets

    def valid_now(self) -> bool:
        if not self.access_token or not self.issued_on:
            return False
        return now_ist() < token_expiry_for(self.issued_on)

    def expires_at(self) -> datetime | None:
        return token_expiry_for(self.issued_on) if self.issued_on else None

    def public(self) -> dict:
        """Everything the browser may see. No token, ever."""
        exp = self.expires_at()
        return {
            "present": bool(self.access_token),
            "valid": self.valid_now(),
            "masked": masked(self.access_token),
            "issued_on": self.issued_on.isoformat() if self.issued_on else None,
            "expires_at": exp.isoformat() if exp else None,
            "source": self.source,
            "user_id": self.user_id,
            "last_error": self.last_error,
            "last_attempt": self.last_attempt,
            "attempts_today": self.attempts_today,
            "auto_login_configured": config.kite_auto_login_configured(),
            "api_configured": config.kite_api_configured(),
            "history": list(self.history[-10:]),
        }


class KiteSession:
    def __init__(self, cache_path: str | None = None):
        self.state = TokenState()
        p = cache_path or config.KITE_TOKEN_CACHE
        if not p:
            p = str(Path(config.DB_PATH).with_name("kite_token.json"))
        self.cache_path = Path(p)
        self._login_url_seen: str | None = None

    # -- events ------------------------------------------------------------

    def _event(self, kind: str, detail: str = "") -> None:
        self.state.history.append({
            "time": now_ist().isoformat(timespec="seconds"),
            "kind": kind,
            "detail": detail,
        })
        self.state.history = self.state.history[-30:]

    # -- cache -------------------------------------------------------------

    def load_cache(self) -> bool:
        try:
            if not self.cache_path.exists():
                return False
            data = json.loads(self.cache_path.read_text())
            issued = date.fromisoformat(data["issued_on"])
            st = TokenState(access_token=data["access_token"], issued_on=issued,
                            source="cache", user_id=data.get("user_id"))
            if not st.valid_now():
                log.info("cached token from %s has expired", issued)
                return False
            self.state.access_token = st.access_token
            self.state.issued_on = issued
            self.state.source = f"cache ({data.get('source', '?')})"
            self.state.user_id = data.get("user_id")
            self._event("cache", f"token from {issued} restored")
            return True
        except Exception as exc:  # noqa: BLE001
            log.warning("token cache unreadable: %s", exc)
            return False

    def _save_cache(self) -> None:
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cache_path.write_text(json.dumps({
                "access_token": self.state.access_token,
                "issued_on": self.state.issued_on.isoformat(),
                "source": self.state.source,
                "user_id": self.state.user_id,
            }))
            try:
                self.cache_path.chmod(0o600)
            except OSError:
                pass
        except Exception as exc:  # noqa: BLE001
            log.warning("could not cache token: %s", exc)

    # -- accessors ---------------------------------------------------------

    @property
    def access_token(self) -> str | None:
        return self.state.access_token if self.state.valid_now() else None

    def auth_header(self) -> dict[str, str]:
        tok = self.access_token
        if not tok:
            return {}
        return {"Authorization": f"token {config.KITE_API_KEY}:{tok}",
                "X-Kite-Version": "3"}

    def login_url(self) -> str:
        return (f"{config.KITE_LOGIN_BASE}/connect/login?v=3"
                f"&api_key={config.KITE_API_KEY}")

    def _adopt(self, token: str, source: str, user_id: str | None) -> dict:
        self.state.access_token = token
        # A token issued before 06:00 IST still dies at 06:00 the SAME day.
        n = now_ist()
        self.state.issued_on = n.date() if n.time() >= dtime(6, 0) else n.date() - timedelta(days=1)
        self.state.source = source
        self.state.user_id = user_id or self.state.user_id
        self.state.last_error = None
        self._save_cache()
        self._event("token", f"new token via {source}")
        log.info("Kite token obtained via %s (%s)", source, masked(token))
        return self.state.public()

    # -- manual paths --------------------------------------------------------

    async def exchange_request_token(self, request_token: str) -> dict:
        """The official step: request_token + checksum -> access_token."""
        request_token = _extract_request_token(request_token)
        if not request_token:
            raise KiteAuthError("That does not look like a request_token.")
        if not config.kite_api_configured():
            raise KiteAuthError("KITE_API_KEY / KITE_API_SECRET are not set in Render.")
        checksum = hashlib.sha256(
            (config.KITE_API_KEY + request_token + config.KITE_API_SECRET).encode()
        ).hexdigest()
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(
                f"{config.KITE_API_BASE}/session/token",
                data={"api_key": config.KITE_API_KEY,
                      "request_token": request_token,
                      "checksum": checksum},
                headers={"X-Kite-Version": "3"},
            )
        body = _json_or_none(r)
        if r.status_code != 200 or not body or body.get("status") != "success":
            msg = (body or {}).get("message") or f"HTTP {r.status_code}"
            self.state.last_error = f"token exchange failed: {msg}"
            self._event("error", self.state.last_error)
            raise KiteAuthError(self.state.last_error)
        data = body["data"]
        return self._adopt(data["access_token"], "request_token", data.get("user_id"))

    def set_access_token(self, token: str, user_id: str | None = None) -> dict:
        token = (token or "").strip()
        if len(token) < 16:
            raise KiteAuthError("That does not look like an access token.")
        return self._adopt(token, "pasted", user_id)

    # -- automated path --------------------------------------------------------

    async def login_automated(self) -> dict:
        """
        Replay the Kite web login and finish with the official token exchange.

        Fails loudly at every step with a message that says WHICH step, because
        the day this breaks you want to know in one glance whether it is the
        password, the TOTP, or Zerodha having changed their login page.
        """
        if not config.kite_auto_login_configured():
            raise KiteAuthError(
                "Automated login needs KITE_API_KEY, KITE_API_SECRET, KITE_USER_ID, "
                "KITE_PASSWORD and KITE_TOTP_SECRET all set in Render.")
        if not secret_looks_valid(config.KITE_TOTP_SECRET):
            raise KiteAuthError("KITE_TOTP_SECRET is not valid Base32.")

        self.state.last_attempt = now_ist().isoformat(timespec="seconds")
        self.state.attempts_today += 1

        try:
            async with httpx.AsyncClient(timeout=30, follow_redirects=True,
                                         headers={"User-Agent": "Mozilla/5.0"}) as client:
                # 1. Open the Connect login page to establish the session cookie
                #    and the sess_id that ties this login to OUR api_key.
                r = await client.get(self.login_url())
                if r.status_code != 200:
                    raise KiteAuthError(f"step 1 (login page): HTTP {r.status_code}")
                sess_id = _find_sess_id(str(r.url), r.text)

                # 2. User id + password.
                r = await client.post(f"{config.KITE_LOGIN_BASE}/api/login",
                                      data={"user_id": config.KITE_USER_ID,
                                            "password": config.KITE_PASSWORD})
                body = _json_or_none(r)
                if r.status_code != 200 or not body or body.get("status") != "success":
                    msg = (body or {}).get("message") or f"HTTP {r.status_code}"
                    raise KiteAuthError(f"step 2 (password): {msg}")
                data = body.get("data") or {}
                request_id = data["request_id"]
                # Zerodha names the 2FA method the account actually uses.
                account_twofa = str(data.get("twofa_type") or "").strip()

                # ABORT BEFORE SPENDING AN ATTEMPT.
                #
                # Zerodha locks an account after three failed 2FA attempts. If
                # the account is not on external TOTP, posting a TOTP code is a
                # guaranteed failure -- so it must never be posted at all. On 2
                # September this account reported 'app_code' and two attempts
                # had already been burned before the type was visible; the whole
                # point of this guard is that the next scheduled 08:45 login
                # cannot finish the job.
                #
                # Nothing is sent to /api/twofa from here. The manual
                # request_token paste is unaffected and still works.
                if account_twofa and account_twofa.lower() != "totp":
                    raise KiteAuthError(
                        f"step 2: this account's 2FA type is '{account_twofa}', not "
                        f"TOTP. Automated login STOPPED before sending anything, to "
                        f"protect the account -- Zerodha locks it after three failed "
                        f"2FA attempts and a TOTP code against an "
                        f"'{account_twofa}' account fails every time. Fix: enable "
                        f"External TOTP in Kite (Profile -> Password & Security), or "
                        f"use the manual request_token paste below.")

                # 3. TOTP. If the current code has under 3 seconds left, wait
                #    for the next one rather than risk it expiring in flight.
                if seconds_remaining() < 3:
                    import asyncio
                    await asyncio.sleep(3)
                code = totp_now(config.KITE_TOTP_SECRET)

                # THREE FIELDS ONLY. Sending an explicit `twofa_type` here is
                # what produced "The requested 2FA type is not available" on 2
                # September: steps 1 and 2 succeeded, so the credentials were
                # fine, and the endpoint rejected the type rather than the code.
                # Zerodha's own web client posts user_id, request_id and
                # twofa_value and nothing else; the request_id already carries
                # which method was requested. `skip_session` is dropped for the
                # same reason -- it is not part of that payload.
                payload = {"user_id": config.KITE_USER_ID,
                           "request_id": request_id,
                           "twofa_value": code}
                r = await client.post(f"{config.KITE_LOGIN_BASE}/api/twofa",
                                      data=payload)
                body = _json_or_none(r)
                # Fallback: if the minimal payload is refused on a type ground,
                # try once more echoing back the type the account itself named.
                # Never a guessed value -- only Zerodha's own.
                if (account_twofa and (r.status_code != 200 or not body
                                       or body.get("status") != "success")
                        and "2fa type" in str((body or {}).get("message", "")).lower()):
                    r = await client.post(f"{config.KITE_LOGIN_BASE}/api/twofa",
                                          data={**payload,
                                                "twofa_type": account_twofa})
                    body = _json_or_none(r)
                if r.status_code != 200 or not body or body.get("status") != "success":
                    msg = (body or {}).get("message") or f"HTTP {r.status_code}"
                    if account_twofa:
                        msg = f"{msg} (your account's 2FA type is '{account_twofa}')"
                    elif "2fa type" in msg.lower():
                        msg = (f"{msg} -- Zerodha did not name a 2FA type for this "
                               f"account, which usually means external TOTP is not "
                               f"enabled on it yet")
                    raise KiteAuthError(f"step 3 (TOTP): {msg}")

                # 4. Re-open the Connect login: with the session now
                #    authenticated, Kite redirects to our redirect URL with the
                #    request_token in the query string. 127.0.0.1 will refuse
                #    the connection -- that is fine; the token is in the URL.
                url = self.login_url()
                if sess_id:
                    url += f"&sess_id={sess_id}"
                request_token = None
                try:
                    r = await client.get(url)
                    request_token = _extract_request_token(str(r.url))
                    if not request_token:
                        # Some flows return the finish page rather than
                        # following through; look in the history too.
                        for h in r.history:
                            loc = h.headers.get("location", "")
                            request_token = _extract_request_token(loc)
                            if request_token:
                                break
                except httpx.ConnectError as exc:
                    # The redirect to 127.0.0.1 failed to connect. The URL we
                    # were sent to is in the exception's request.
                    req = getattr(exc, "request", None)
                    if req is not None:
                        request_token = _extract_request_token(str(req.url))
                except httpx.HTTPError as exc:
                    req = getattr(exc, "request", None)
                    if req is not None:
                        request_token = _extract_request_token(str(req.url))
                if not request_token:
                    raise KiteAuthError(
                        "step 4 (redirect): no request_token in the redirect. "
                        "Zerodha may have changed the login flow; use the manual paste.")

            # 5. The official exchange.
            result = await self.exchange_request_token(request_token)
            self.state.source = "automated"
            self._save_cache()
            return result

        except KiteAuthError as exc:
            self.state.last_error = str(exc)
            self._event("error", str(exc))
            log.warning("automated login failed: %s", exc)
            raise
        except Exception as exc:  # noqa: BLE001
            msg = f"automated login: {type(exc).__name__}: {exc}"
            self.state.last_error = msg
            self._event("error", msg)
            log.exception(msg)
            raise KiteAuthError(msg) from exc

    def invalidate(self, reason: str) -> None:
        """Called when the API says the token is dead (403 TokenException)."""
        if self.state.access_token:
            self._event("invalidated", reason)
        self.state.access_token = None
        self.state.issued_on = None
        self.state.last_error = reason

    def new_day(self) -> None:
        self.state.attempts_today = 0


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

_REQ_TOKEN_RE = re.compile(r"request_token=([A-Za-z0-9]+)")


def _extract_request_token(text: str) -> str | None:
    """Accepts a bare token or a whole redirect URL."""
    text = (text or "").strip()
    if not text:
        return None
    m = _REQ_TOKEN_RE.search(text)
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9]{16,64}", text):
        return text
    try:
        q = parse_qs(urlparse(text).query)
        if q.get("request_token"):
            return q["request_token"][0]
    except Exception:  # noqa: BLE001
        pass
    return None


def _find_sess_id(url: str, html: str) -> str | None:
    try:
        q = parse_qs(urlparse(url).query)
        if q.get("sess_id"):
            return q["sess_id"][0]
    except Exception:  # noqa: BLE001
        pass
    m = re.search(r"sess_id=([A-Za-z0-9_-]+)", html or "")
    return m.group(1) if m else None


def _json_or_none(r: httpx.Response) -> dict | None:
    try:
        body = r.json()
        return body if isinstance(body, dict) else None
    except Exception:  # noqa: BLE001
        return None


def unix_now() -> int:
    return int(time.time())


# The one session both hubs share (Strategy 1 and Strategies 2 & 3).
session = KiteSession()
