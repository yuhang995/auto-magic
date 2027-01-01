from itertools import repeat
from types import SimpleNamespace

import pytest

from client.google_login import GoogleLoginBridge
from client.google_otp import authenticator_code
from client.hubstudio.api import GmailCredentials

EMAIL = "operator@example.test"
SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
SIGN_IN = {"error": "sign-in", "loginTab": 7}


class Browser:
    def __init__(self, states):
        self.states = iter(states)
        self.calls = []

    def send(self, op, **data):
        self.calls.append((op, data))
        if op == "login":
            if data["action"] == "submit":
                return {"state": "submitted"}
            state = next(self.states)
            if isinstance(state, dict):
                return state
            return {"state": state, "documentId": state + "-document"}
        return SIGN_IN if len(self.calls) == 1 else {"tab": 7}


def login(browser, password="test-password", start=61):
    clock = SimpleNamespace(now=0)
    reads = []

    def credentials():
        reads.append(True)
        return GmailCredentials(password, SECRET)

    return GoogleLoginBridge(
        browser,
        EMAIL,
        credentials,
        lambda: True,
        lambda _: None,
        clock=lambda: clock.now,
        wall_clock=lambda: start + clock.now,
        sleep=lambda seconds: setattr(clock, "now", clock.now + seconds),
    ), reads


def test_signed_in_session_does_not_read_hub_credentials():
    class SignedIn:
        def send(self, op, **data):
            return {"tab": 7}

    bridge, reads = login(SignedIn())
    assert bridge.send("start", email=EMAIL) == {"tab": 7}
    assert not reads


def test_login_submits_current_code_without_sending_seed_and_resumes_original_entry():
    assert authenticator_code(SECRET, 59) == "287082"
    browser = Browser(["chooser", "identifier", "password", "authenticator", "totp", "done"])
    bridge, reads = login(browser)
    assert bridge.send("start", email=EMAIL) == {"tab": 7}
    assert len(reads) == 1
    assert browser.calls[0] == browser.calls[-1] == ("start", {"email": EMAIL})
    submissions = [data for op, data in browser.calls if op == "login" and data["action"] == "submit"]
    assert [(data["step"], data["value"]) for data in submissions] == [
        ("chooser", ""),
        ("identifier", EMAIL),
        ("password", "test-password"),
        ("authenticator", ""),
        ("totp", authenticator_code(SECRET, 61)),
    ]
    assert {data["tab"] for data in submissions} == {7}
    assert all(data["documentId"] == data["step"] + "-document" for data in submissions)
    assert SECRET not in repr(browser.calls)


def test_totp_already_on_screen_uses_fresh_window_with_no_password():
    browser = Browser(["totp"] * 4 + ["done"])
    bridge, _ = login(browser, password="", start=59)
    assert bridge.send("page", request={"action": "read"}) == {"tab": 7}
    submissions = [data for _, data in browser.calls if data.get("action") == "submit"]
    assert [data["value"] for data in submissions] == [authenticator_code(SECRET, 60)]


def test_passkey_enrollment_is_dismissed_with_not_now_and_login_continues():
    browser = Browser(["passkey", "done"])
    bridge, _ = login(browser)
    assert bridge.send("start", email=EMAIL) == {"tab": 7}
    submissions = [data for _, data in browser.calls if data.get("action") == "submit"]
    assert [(data["step"], data["value"]) for data in submissions] == [("passkey", "")]


@pytest.mark.parametrize(
    "op, data", [("page", {"request": {"action": "submit"}}), ("api", {"action": "apply"})]
)
def test_google_login_never_replays_an_ads_write(op, data):
    browser = Browser([])
    bridge, reads = login(browser)
    assert bridge.send(op, **data) == SIGN_IN
    assert browser.calls == [(op, data)]
    assert not reads


def test_passive_ads_read_never_starts_a_google_sign_in():
    browser = Browser([])
    bridge, reads = login(browser)
    read = {"action": "read", "probeOnly": True}
    assert bridge.send("page", allow_login=False, request=read) == SIGN_IN
    assert browser.calls == [("page", {"request": read})] and not reads


def test_routed_recovery_login_does_not_replay_any_ads_operation():
    browser = Browser(["identifier", "password", "totp", "done"])
    bridge, reads = login(browser)
    assert bridge.send("recover-intro", target={"email": EMAIL}) == {"recoveryLoginComplete": True}
    assert len(reads) == 1
    assert [op for op, _ in browser.calls if op != "login"] == ["recover-intro"]


def test_unsupported_challenge_pauses_without_fetching_or_submitting_credentials():
    browser = Browser(["manual"])
    bridge, reads = login(browser)
    assert bridge.send("start", email=EMAIL) == SIGN_IN
    assert [op for op, _ in browser.calls] == ["start", "login"]
    assert not reads


@pytest.mark.parametrize("eventual_state", ["password", "account-mismatch", "account-missing"])
def test_password_waits_for_account_evidence_without_replaying_identifier(eventual_state):
    missing = {"state": "manual", "step": "password", "reason": "account-missing"}
    if eventual_state == "password":
        tail = ["password", "done"]
    elif eventual_state == "account-mismatch":
        tail = [dict(missing, reason=eventual_state)]
    else:
        # Missing controls no longer pause the run; a real conflict still does.
        tail = list(repeat(missing, 30)) + [dict(missing, reason="account-mismatch")]
    browser = Browser(["identifier", missing, *tail])
    bridge, reads = login(browser)
    pauses = []
    bridge.on_pause = lambda step, reason: pauses.append((step, reason))
    result = bridge.send("start", email=EMAIL)
    submitted = [entry["step"] for _, entry in browser.calls if entry.get("action") == "submit"]
    assert len(reads) == 1
    if eventual_state == "password":
        assert result == {"tab": 7} and submitted == ["identifier", "password"] and not pauses
    else:
        assert result == SIGN_IN and submitted == ["identifier"]
        assert pauses == [("password", "account-mismatch")]
        assert len(browser.calls) == (5 if eventual_state == "account-mismatch" else len(browser.calls))
        if eventual_state == "account-missing":
            assert len(browser.calls) > 5


def test_password_waits_for_account_then_controls_and_uses_fresh_proof():
    def pending(reason):
        return {"state": "manual", "step": "password", "reason": reason}

    states = [
        "identifier",
        *(["loading"] * 27),
        pending("account-missing"),
        pending("control-missing"),
        pending("control-disabled"),
        "password",
        "done",
    ]
    browser = Browser(states)
    bridge, reads = login(browser)
    assert bridge.send("start", email=EMAIL) == {"tab": 7}
    assert bridge.clock() > 10 and len(reads) == 1
    submissions = [entry for _, entry in browser.calls if entry.get("action") == "submit"]
    assert [entry["step"] for entry in submissions] == ["identifier", "password"]
    assert submissions[-1]["documentId"] == "password-document"


@pytest.mark.parametrize(
    "reason", ["security-check", "page-warning", "account-ambiguous", "account-mismatch"]
)
def test_account_wait_stops_on_a_conflict_or_warning(reason):
    missing = {"state": "manual", "step": "password", "reason": "account-missing"}
    browser = Browser([missing, dict(missing, reason=reason)])
    bridge, reads = login(browser)
    pauses = []
    bridge.on_pause = lambda step, cause: pauses.append((step, cause))
    assert bridge.send("start", email=EMAIL) == SIGN_IN
    assert pauses == [("password", reason)] and not reads
    assert not any(entry.get("action") == "submit" for _, entry in browser.calls)


def test_incomplete_controls_cannot_renew_the_wait_or_trigger_a_second_submit():
    states = [
        {"state": "manual", "step": "password", "reason": reason}
        for reason in ("account-missing", "control-disabled")
    ]
    browser = Browser(["identifier"] + states * 20 + [{"state": "manual", "step": "password", "reason": "account-mismatch"}])
    bridge, _ = login(browser)
    assert bridge.send("start", email=EMAIL) == SIGN_IN
    assert len(browser.calls) > 20
    assert [entry["step"] for _, entry in browser.calls if entry.get("action") == "submit"] == [
        "identifier"
    ]


@pytest.mark.parametrize(
    "states, password, expected, submitted",
    [
        (["password"], "", ("password", "password-unavailable"), 0),
        (["password"] + ["loading"] * 60 + ["done"], "fixture", None, 1),
        (["loading"] * 120 + ["done"], "fixture", None, 0),
    ],
)
def test_login_pause_explains_missing_input_and_timeouts(states, password, expected, submitted):
    browser = Browser(states)
    bridge, _ = login(browser, password=password)
    pauses = []
    bridge.on_pause = lambda step, reason: pauses.append((step, reason))
    assert bridge.send("start", email=EMAIL) == ({"tab": 7} if expected is None else SIGN_IN)
    assert pauses == ([expected] if expected else [])
    assert sum(data.get("action") == "submit" for _, data in browser.calls) == submitted
