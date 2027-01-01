"""No external calls. Drive the persisted job through a fixture bridge and simulated clock."""

import json
import sqlite3
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from openpyxl import load_workbook
from test_ads import device as device
from test_ads import request

from client import ads, ads_api, ads_inputs, storage
from client.ads_api import ApiFlow
from client.ads_flow import Flow, Pause
from client.ads_state import Checkpoint
from client.storage import ClientError
from client.workflows.transport import Unconfirmed

FIXTURE = json.loads((Path(__file__).parent / "fixtures/api-transition.json").read_bytes())
PROJECT = FIXTURE["existing"]


class Browser:
    def __init__(self, **overrides: str) -> None:
        self.pages = {
            **FIXTURE["normal"],
            "serviceaccounts": "absent",
            "serviceaccount": "blank",
            **overrides,
        }
        self.actions: list[str] = []
        self.project = ""
        self.lose = ""
        self.no_result = False
        self.starting = 0
        self.created_tabs = 0
        self.service_account_added = False

    def send(self, op: str, **data: Any) -> dict[str, Any]:
        target = data["target"]
        assert op == "api" and set(target) <= {"email", "project", "cid", "serviceAccount"}
        assert (target["email"], target["cid"]) == (FIXTURE["email"], FIXTURE["cid"])
        if self.project:
            assert self.project == target["project"]
        self.project = target["project"]
        action = data["action"]
        if action == "users":
            if data["tab"] is None:
                self.created_tabs += 1
                return {"state": "opened", "tab": 12}
            assert data["tab"] == 12
            if self.starting:
                self.starting -= 1
                return {"state": "missing"}
            result = {"state": "admin", "adminId": "users", "tab": 12}
            if "serviceAccount" in target:
                result["serviceAccountAdded"] = self.service_account_added
            return result
        if action == "invite":
            assert target["serviceAccount"] == (
                "google-ads-api@" + target["project"] + ".iam.gserviceaccount.com"
            )
            assert data["screen"] == "users" and data["adminId"] == "users" and data["tab"] == 12
            assert data["cloudTab"] == 13 and data["documentId"] == "users"
            self.actions.append(action)
            self.service_account_added = True
            if self.lose == action:
                raise Unconfirmed("模拟回执丢失")
            return {"state": "clicked"}
        assert data["adminId"] == "users" and data["tab"] == 12
        screen = data["screen"]
        if action == "open":
            assert data["cloudTab"] in {None, 13}
            return {"state": "opened", "cloudTab": 13}
        assert data["cloudTab"] == 13
        if action == "read":
            return {"state": self.pages[screen], "documentId": screen}
        assert data["documentId"] == screen
        self.actions.append(action)
        if action == "prepare":
            self.pages["serviceaccount" if screen == "serviceaccount" else "create"] = "ready"
            return {"state": "prepared"}
        if action == "enable":
            self.pages["library"] = "enabled"
        if action == "apply" and not self.no_result:
            self.pages["overview"] = "approved"
        if action == "service":
            assert screen == "serviceaccount"
            self.pages["serviceaccounts"] = "created"
        if self.lose == action:
            raise Unconfirmed("模拟回执丢失")
        return {"state": "clicked"}


def run(record: Checkpoint, browser: Browser) -> str:
    now = [0.0]

    def tick(seconds: float) -> None:
        now[0] += seconds
        assert now[0] < 450

    return ApiFlow(
        record,
        browser,
        lambda *_: None,
        lambda: False,
        clock=lambda: now[0],
        sleep=tick,
    ).run()[0]


def new(device: SimpleNamespace, project: str = PROJECT, *actions: str) -> Checkpoint:
    return ads._new(device.root, device.profile, request("api", list(actions), api_project=project))


@pytest.mark.parametrize("action", ["create", "enable", "apply"])
def test_lost_click_reply_is_recovered_only_by_readback(device: SimpleNamespace, action: str) -> None:
    record = new(device, "new", "create_project", "enable_api", "apply_explorer")
    browser = Browser()
    browser.lose = action
    with pytest.raises(Unconfirmed):
        run(record, browser)
    restored = ads._load(device.root, device.profile, record.task.task_id)
    assert restored.state["api_job"]["waiting"] == action
    assert run(restored, browser) == "api_approved"
    assert browser.actions == ["prepare", "create", "enable", "apply"]
    assert browser.created_tabs == 1 and browser.project.startswith("gmc-ads-")
    assert browser.project not in str(ads.history(device.root))


@pytest.mark.parametrize("outcome", FIXTURE["decisions"])
def test_existing_decisions_do_not_reapply(device: SimpleNamespace, outcome: str) -> None:
    browser = Browser(library="enabled", overview=outcome)
    assert run(new(device), browser) == "api_" + outcome
    assert not browser.actions


def test_pending_recheck_stays_read_only(device: SimpleNamespace) -> None:
    record = new(device, PROJECT, "apply_explorer")
    browser = Browser(library="enabled", overview="pending")
    assert run(record, browser) == "api_pending"
    record.save("待审核", "api_pending")
    restored = ads._load(device.root, device.profile, record.task.task_id)
    browser.pages["overview"] = "eligible"
    with pytest.raises(Pause):
        run(restored, browser)
    browser.pages["overview"] = "approved"
    assert run(restored, browser) == "api_approved"
    assert not browser.actions


def test_other_row_cannot_submit_same_project_during_uncertainty(device: SimpleNamespace) -> None:
    record = new(device, PROJECT, "apply_explorer")
    browser = Browser(library="enabled")
    browser.no_result = True
    with pytest.raises(Unconfirmed):
        run(record, browser)
    restored = ads._load(device.root, device.profile, record.task.task_id)
    with pytest.raises(Unconfirmed):
        run(restored, browser)
    other = ads._new(device.root, device.profile, replace(record.task, task_id="new-id"))
    with pytest.raises(ClientError, match="本机已有"):
        run(other, browser)
    assert browser.actions == ["apply"]
    assert not other.state["api_job"].get("waiting")


@pytest.mark.parametrize("block", FIXTURE["blocking"])
def test_ambiguous_or_manual_pages_never_spend_grants(device: SimpleNamespace, block: str) -> None:
    browser = Browser(library=block)
    with pytest.raises(Pause):
        run(new(device, PROJECT, "enable_api", "apply_explorer"), browser)
    assert not browser.actions


def test_new_tab_not_ready_retried_without_reopening(device: SimpleNamespace) -> None:
    browser = Browser()
    browser.starting = 2
    assert run(new(device), browser) == "api_disabled"
    assert browser.created_tabs == 1 and not browser.actions


@pytest.mark.parametrize("confirmed_cid", [FIXTURE["cid"], None, "invalid"])
def test_api_without_supplied_cid_requires_a_verified_customer(device, confirmed_cid):
    task = request("api", api_project=PROJECT, cid="")
    record = ads._new(device.root, device.profile, task)

    class DiscoveringBrowser(Browser):
        def send(self, op, **data):
            if not data["target"]["cid"]:
                assert data["action"] == "users" and data["resolveAccount"] is True
                if data["tab"] is None:
                    return {"state": "opened", "tab": 12}
                result = {"state": "admin", "adminId": "users", "tab": 12}
                return {**result, "cid": confirmed_cid} if confirmed_cid is not None else result
            return super().send(op, **data)

    browser = DiscoveringBrowser()
    if confirmed_cid != FIXTURE["cid"]:
        with pytest.raises(Pause, match="未能核实当前 Ads 客户编号"):
            run(record, browser)
        assert "tab" not in record.state["api_job"]
        return
    assert run(record, browser) == "api_disabled"
    restored = ads._load(device.root, device.profile, task.task_id)
    assert restored.state["cid"] == confirmed_cid and restored.task.params["cid"] == ""


def test_minimal_review_payload_preserves_only_planned_api_actions(device: SimpleNamespace) -> None:
    task = request(
        "resume", ["apply_explorer", "settings"], api_project=PROJECT, billing={"name": "mock"}
    )
    record = ads._new(device.root, device.profile, task)
    ads_api.remember_plan(record)
    Flow(record, Browser(), lambda *_: None, lambda: False)._minimize()
    record.save("审核中", "reviewing")
    restored = ads._load(device.root, device.profile, task.task_id)
    assert restored.task.mode == "check" and "billing" not in restored.task.params
    ads_api.activate_plan(restored)
    resumed = ads._load(device.root, device.profile, task.task_id)
    assert resumed.task.mode == "api" and resumed.task.authorization == {"actions": ["apply_explorer"]}
    assert set(resumed.task.params) == {"email", "cid", "api_project"}


@pytest.mark.parametrize("project", FIXTURE["bad"])
def test_invalid_project(project: str) -> None:
    with pytest.raises(ClientError):
        request("api", api_project=project)


def test_task_scope() -> None:
    for mode, project, actions in [
        ("api", PROJECT, ["terms"]),
        ("api", "new", []),
        ("api", PROJECT, ["create_project"]),
        ("check", PROJECT, []),
        ("resume", "", ["apply_explorer"]),
    ]:
        with pytest.raises(ClientError):
            request(mode, actions, api_project=project)
    with pytest.raises(ClientError):
        request("api", api_project=PROJECT, email="")
    with pytest.raises(ClientError):
        request("api", api_project=PROJECT, billing={"name": "local"})
    task = request("api", ["apply_explorer"], api_project=PROJECT)
    assert ads_inputs.parse_json_tasks(json.dumps([asdict(task)])) == [task]


def test_api_template_roundtrip_only_selected_grants(tmp_path: Path) -> None:
    path = tmp_path / "local.xlsx"
    ads_inputs.write_template(path)
    book = load_workbook(path)
    values = {
        "task_id": "fixture",
        "environment": "10001",
        "mode": "Ads API 接入",
        "params.email": FIXTURE["email"],
        "params.cid": FIXTURE["cid"],
        "params.api_project": PROJECT,
        "allow.enable_api": "是",
        "allow.apply_explorer": "否",
    }
    book.active.append([values.get(key, "") for key in ads_inputs._COLUMNS])
    book.save(path)
    (task,) = ads_inputs.load_tasks(path)
    assert task.mode == "api" and task.params["api_project"] == PROJECT
    assert task.authorization["actions"] == ["enable_api"]


def test_old_template_cannot_gain_unlabelled_grants(tmp_path: Path) -> None:
    path = tmp_path / "local.xlsx"
    ads_inputs.write_template(path)
    book = load_workbook(path)
    sheet = book.active
    width = len(ads_inputs._ENV_COLUMNS)
    sheet.delete_cols(width + 1, len(ads_inputs._COLUMNS) - width)
    sheet.append(["fixture", "10001", "仅检查状态", FIXTURE["email"], FIXTURE["cid"]])
    book.save(path)
    assert ads_inputs.load_tasks(path)[0].authorization == {"actions": []}
    sheet.cell(2, width + 4, "是")
    book.save(path)
    with pytest.raises(ClientError):
        ads_inputs.load_tasks(path)


def test_same_project_ledger_has_no_raw_inputs(device: SimpleNamespace) -> None:
    record = new(device, PROJECT, "enable_api", "apply_explorer")
    assert run(record, Browser()) == "api_approved"
    with storage.writing(device.root) as db:
        rows = db.execute("SELECT fingerprint FROM ads_api_intents").fetchall()
        assert len(rows) == 2 and all(len(row[0]) == 64 for row in rows)
        dump = "".join(db.iterdump())
        assert all(value not in dump for value in (PROJECT, FIXTURE["cid"], FIXTURE["email"]))


def test_cancel_proven_before_dispatch_releases_intent_for_same_task(device: SimpleNamespace) -> None:
    record = new(device, PROJECT, "apply_explorer")
    browser = Browser(library="enabled")
    now = [0.0]
    cancelled = [False]

    def notice(stage: str, message: str) -> None:
        if record.state["api_job"].get("waiting") == "apply":
            cancelled[0] = True

    with pytest.raises(Pause):
        ApiFlow(
            record,
            browser,
            notice,
            lambda: cancelled[0],
            clock=lambda: now[0],
            sleep=lambda s: now.__setitem__(0, now[0] + s),
        ).run()
    assert not browser.actions
    restored = ads._load(device.root, device.profile, record.task.task_id)
    job = restored.state["api_job"]
    assert job.get("waiting") is None and "apply" not in job.get("used", [])
    with storage.writing(device.root) as db:
        assert db.execute("SELECT COUNT(*) FROM ads_api_intents").fetchone()[0] == 0
    # The same task (not a new task) may retry and completes with one click.
    assert run(restored, browser) == "api_approved"
    assert browser.actions == ["apply"]
    with storage.writing(device.root) as db:
        assert db.execute("SELECT COUNT(*) FROM ads_api_intents").fetchone()[0] == 1


def test_reporter_error_before_dispatch_releases_intent(device: SimpleNamespace) -> None:
    record = new(device, PROJECT, "apply_explorer")
    browser = Browser(library="enabled")
    now = [0.0]

    def fail_report(stage: str, message: str) -> None:
        if record.state["api_job"].get("waiting") == "apply":
            raise RuntimeError("simulated progress journal failure")

    with pytest.raises(RuntimeError):
        ApiFlow(
            record,
            browser,
            fail_report,
            lambda: False,
            clock=lambda: now[0],
            sleep=lambda s: now.__setitem__(0, now[0] + s),
        ).run()
    assert not browser.actions
    restored = ads._load(device.root, device.profile, record.task.task_id)
    job = restored.state["api_job"]
    assert job.get("waiting") is None and "apply" not in job.get("used", [])
    with storage.writing(device.root) as db:
        assert db.execute("SELECT COUNT(*) FROM ads_api_intents").fetchone()[0] == 0


@pytest.mark.parametrize("fail_at", ["INSERT", "DELETE"])
def test_intent_transaction_failure_keeps_memory_and_ledger_consistent(
    device: SimpleNamespace, fail_at: str
) -> None:
    record = new(device, PROJECT, "apply_explorer")
    record.state["api_job"] = {"project": PROJECT}
    job = record.state["api_job"]
    with storage.writing(device.root) as db:
        db.execute(f"""CREATE TRIGGER qa_fail BEFORE {fail_at} ON ads_api_intents
                       BEGIN SELECT RAISE(ABORT, 'simulated journal error'); END""")
    try:
        if fail_at == "INSERT":
            with pytest.raises(sqlite3.IntegrityError):
                record.reserve_api_intent("apply", "failed registration")
            assert job.get("waiting") is None and "apply" not in job.get("used", [])
            with storage.writing(device.root) as db:
                assert db.execute("SELECT COUNT(*) FROM ads_api_intents").fetchone()[0] == 0
        else:
            record.reserve_api_intent("apply", "registered")
            with pytest.raises(sqlite3.IntegrityError):
                record.release_api_intent("apply", "failed release")
            assert job.get("waiting") == "apply" and "apply" in job.get("used", [])
            with storage.writing(device.root) as db:
                assert db.execute("SELECT COUNT(*) FROM ads_api_intents").fetchone()[0] == 1
    finally:
        with storage.writing(device.root) as db:
            db.execute("DROP TRIGGER IF EXISTS qa_fail")


def test_service_account_followup_creates_then_invites_admin(device: SimpleNamespace) -> None:
    record = new(
        device, PROJECT, "apply_explorer", "create_service_account", "add_service_account_user"
    )
    browser = Browser(library="enabled", overview="approved")
    assert run(record, browser) == "api_approved"
    assert browser.actions == ["prepare", "service", "invite"]
    job = record.state["api_job"]
    assert job["service_account"] == "google-ads-api@" + PROJECT + ".iam.gserviceaccount.com"
    assert job["service_account_user"] is True
    assert job.get("waiting") is None and job.get("review") is None


def test_service_account_create_lost_reply_is_confirmed_only_by_readback(
    device: SimpleNamespace,
) -> None:
    record = new(
        device, PROJECT, "create_service_account", "add_service_account_user"
    )
    browser = Browser(library="enabled", overview="approved")
    browser.lose = "service"
    with pytest.raises(Unconfirmed):
        run(record, browser)
    restored = ads._load(device.root, device.profile, record.task.task_id)
    assert restored.state["api_job"]["waiting"] == "service"
    assert run(restored, browser) == "api_approved"
    assert browser.actions == ["prepare", "service", "invite"]
    assert restored.state["api_job"]["service_account_user"] is True


def test_invite_lost_reply_is_confirmed_without_reinviting(device: SimpleNamespace) -> None:
    record = new(
        device, PROJECT, "create_service_account", "add_service_account_user"
    )
    browser = Browser(library="enabled", overview="approved")
    browser.lose = "invite"
    with pytest.raises(Unconfirmed):
        run(record, browser)
    restored = ads._load(device.root, device.profile, record.task.task_id)
    assert restored.state["api_job"]["waiting"] == "invite"
    assert run(restored, browser) == "api_approved"
    assert browser.actions == ["prepare", "service", "invite"]
    with storage.writing(device.root) as db:
        assert db.execute("SELECT COUNT(*) FROM ads_api_intents").fetchone()[0] == 2
