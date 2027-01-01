"""Resume an Ads operation after an enrolled Google Authenticator sign-in."""

import time
from collections.abc import Callable
from typing import Any, Protocol

from .google_otp import PERIOD, authenticator_code
from .hubstudio.api import GmailCredentials
from .storage import ClientError

_SELECTIONS = {"chooser", "authenticator", "passkey"}
_STEPS = {"chooser": 1, "identifier": 2, "password": 3, "authenticator": 4, "totp": 5, "passkey": 6}
_LOGIN_SECONDS = 40
_TRANSITION_SECONDS = 10
_RENDER_SECONDS = 10


def waiting_for_controls(reply: dict) -> bool:
    """A supported login page may have changed routes before its controls rendered."""
    if reply.get("state") != "manual":
        return False
    step, reason = reply.get("step"), reply.get("reason")
    if reason == "account-missing":
        return step in ("password", "authenticator", "totp")
    return step in ("password", "totp") and reason in ("control-missing", "control-disabled")


class AdsBridge(Protocol):
    def send(self, op: str, **data: Any) -> dict[str, Any]: ...


class GoogleLoginBridge:
    def __init__(
        self,
        bridge: AdsBridge,
        email: str,
        credentials: Callable[[], GmailCredentials | None],
        active: Callable[[], bool],
        progress: Callable[[str], None],
        *,
        on_pause: Callable[[str, str], None] = lambda step, reason: None,
        clock=time.monotonic,
        wall_clock=time.time,
        sleep=time.sleep,
    ):
        self.bridge = bridge
        self.email = email
        self.credentials = credentials
        self.active = active
        self.progress = progress
        self.on_pause = on_pause
        self.clock = clock
        self.wall_clock = wall_clock
        self.sleep = sleep
        self.attempted_tabs: set[int] = set()

    def send(self, op: str, *, allow_login: bool = True, **data: Any) -> dict[str, Any]:
        reply = self.bridge.send(op, **data)
        tab = reply.get("loginTab")
        # Reissue only entry or read operations. An Ads submission can never
        # be replayed as a consequence of logging in.
        can_resume = (
            op == "start"
            or (op == "recover-intro" and reply.get("error") == "sign-in")
            or (op == "page" and data.get("request", {}).get("action") == "read")
            or (op == "api" and data.get("action") in {"users", "read"})
        )
        if (
            allow_login
            and can_resume
            and self.email
            and type(tab) is int
            and tab > 0
            and tab not in self.attempted_tabs
            and self._login(tab)
            and self.active()
        ):
            if op == "recover-intro":
                # Start a new read-only verification window after sign-in.
                return {"recoveryLoginComplete": True}
            return self.bridge.send(op, **data)
        return reply

    def _login(self, tab: int) -> bool:
        self.attempted_tabs.add(tab)
        previous = 0
        credentials = None
        current_step = ""
        waiting_reason = ""

        def pause(reason: str) -> bool:
            self.on_pause(current_step, reason)
            return False

        while self.active():
            state = self.bridge.send("login", action="read", tab=tab, email=self.email)
            step = state.get("state", "manual")
            page_step = state.get("step")
            if step in _STEPS:
                current_step = step
            elif page_step in _STEPS:
                current_step = page_step
            if step == "done":
                return True
            # Give a newly reached page one bounded render window. Alternating
            # missing/disabled controls never renew it or replay a submission.
            if waiting_for_controls(state) and _STEPS[page_step] > previous:
                if not waiting_reason:
                    self.progress("正在等待 Google 登录页显示账号和可用控件…")
                waiting_reason = state["reason"]
                self.sleep(0.35)
                continue
            if step == "loading" or (step in _STEPS and _STEPS[step] == previous):
                self.sleep(0.35)
                continue
            if step not in _STEPS:
                return pause(state.get("reason", "login-unconfirmed"))
            if _STEPS[step] < previous or not state.get("documentId"):
                return pause("page-changed")
            waiting_reason = ""
            if credentials is None:
                try:
                    credentials = self.credentials()
                except ClientError:
                    return pause("credentials-unavailable")
                if not credentials:
                    return pause("credentials-unavailable")
                if not credentials.otp_secret:
                    return pause("authenticator-unavailable")
                self.progress("正在使用此环境关联的 Google 账号完成登录…")
            if step in _SELECTIONS:
                value = ""
            elif step == "identifier":
                value = self.email
            elif step == "password":
                value = credentials.password
            else:
                now = self.wall_clock()
                if PERIOD - now % PERIOD < 5:
                    # Wait for a fresh code, with a fresh read of the page before submitting it.
                    self.sleep(0.35)
                    continue
                value = authenticator_code(credentials.otp_secret, now)
            if not value and step not in _SELECTIONS:
                return pause("password-unavailable" if step == "password" else "invalid-entry")
            if not self.active():
                break
            result = self.bridge.send(
                "login",
                action="submit",
                tab=tab,
                email=self.email,
                step=step,
                documentId=state["documentId"],
                value=value,
            )
            if result.get("state") != "submitted":
                return pause(result.get("reason", "login-unconfirmed"))
            previous = _STEPS[step]
        if not self.active():
            return pause("stopped")
        return False
