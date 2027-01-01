"""Local contract, state and exactly-once checks for Google Ads tasks."""

import json
from contextlib import closing, contextmanager, nullcontext
from dataclasses import asdict, replace
from itertools import cycle
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from conftest import mock_environment_pages
from openpyxl import load_workbook

from client import ads, ads_catalog, ads_inputs, storage
from client.ads_flow import SIGNUP_ENTRY_WAIT_SECONDS, Flow, Pause
from client.ads_state import Checkpoint, find
from client.hubstudio import Environments
from client.storage import ClientError, vault
from client.tasks import journal
from client.workflows.transport import Unconfirmed
from contracts.ads_catalog import WORKFLOW_ID, graph_digest, normalize_graph

DEFINITION = Path("deploy/automa/extension/ads-onboarding.automa.json")
TARGET = {"cid": "1234567890", "email": "member@example.test"}


def request(mode="resume", actions=(), **extra):
    task = {
        "task_id": "local-01",
        "mode": mode,
        "environment": "10001",
        "params": dict(TARGET, **extra),
        "authorization": {"actions": list(actions)},
    }
    if "pay" in actions:
        task["authorization"].update(amount="2.50", currency="USD")
    return ads_inputs.parse_request(task)


@pytest.fixture
def device(tmp_path, monkeypatch):
    storage.initialize(tmp_path)
    profile = replace(
        storage.profile(tmp_path),
        member="tester",
        token_ref="device-ref",
        server_url="https://example.test",
    )
    storage.save_profile(tmp_path, profile)
    keys = {}

    def write(origin, data):
        key = str(uuid4())
        keys[origin, key] = data
        return key

    def forget(origin, key):
        # Two batch workers can both observe the same pending cleanup.
        keys.pop((origin, key), None)
        return True

    monkeypatch.setattr(vault, "write", write)
    monkeypatch.setattr(vault, "read", lambda origin, key: keys[origin, key])
    monkeypatch.setattr(vault, "forget", forget)
    graph = normalize_graph(json.loads(DEFINITION.read_text()))
    value = {"workflow_id": WORKFLOW_ID, "version": "1.2.3", "digest": graph_digest(graph)}
    catalog = {"revision": 1, "username": "tester", "role": "member", "items": [value]}

    def get(user, path):
        assert user == profile
        return catalog if path == "catalog" else dict(value, graph=graph)

    monkeypatch.setattr(ads_catalog, "_get", get)
    ads_catalog.sync(tmp_path)
    return SimpleNamespace(root=tmp_path, profile=profile, keys=keys, graph=graph, catalog=catalog)


def test_import_consistency_and_no_template_authorization(tmp_path):
    path = tmp_path / "ads.xlsx"
    ads_inputs.write_template(path)
    book = load_workbook(path)
    book.active.append(["local-01", "10001", "首次开户", TARGET["email"], "123-456-7890", "test.com"])
    book.save(path)
    [from_sheet] = ads_inputs.load_tasks(path)
    task = request("create", website_url="https://test.com/")
    assert task == from_sheet
    assert "test.com" not in repr(task) and task.authorization["actions"] == []
    book.active.append(["local-01", "10001", "首次开户", TARGET["email"], "123-456-7890", "test.com"])
    book.save(path)
    with pytest.raises(ClientError, match="重复"):
        ads_inputs.load_tasks(path)
    with pytest.raises(ClientError, match="重复"):
        ads_inputs.parse_json_tasks('{"environment":"1","environment":"2"}')
    with pytest.raises(ClientError, match="仅检查"):
        request("check", actions=["pay"])
    with pytest.raises(ClientError, match="本机选择"):
        request(identity={"front": "/a/file.jpg", "document_type": "passport"})


def test_version_is_pinned_and_members_cannot_launch_drafts(device):
    assert ads_catalog.cached(device.root)["items"][0]["version"] == "1.2.3"
    with pytest.raises(ClientError, match="管理员"):
        ads._new(device.root, device.profile, request(), device.graph)
    record = ads._new(device.root, device.profile, request(), None)
    device.catalog["revision"] = 2
    device.catalog["items"][0]["version"] = "1.3.0"
    ads_catalog.sync(device.root)
    assert ads_catalog.cached(device.root)["items"][0]["version"] == "1.3.0"
    assert ads._load(device.root, device.profile, record.task.task_id).version == "1.2.3"
    with pytest.raises(ClientError, match="已存在"):
        ads._new(device.root, device.profile, request())
    with storage.writing(device.root) as db:
        db.execute("UPDATE ads_versions SET graph='{}' WHERE version='1.2.3'")
    with pytest.raises(ClientError, match="校验"):
        ads._load(device.root, device.profile, record.task.task_id)


def test_temporary_data_sealed_before_pause_and_removed_after_success(device):
    data = request("create", website_url="example.test", billing={"name": "test-private-name"})
    record = ads._new(device.root, device.profile, data)
    record.state["used"] = ["settings"]
    record.save("已暂停", "paused")
    assert len(device.keys) == 1
    with closing(storage._read(device.root)) as db:
        snapshot = "".join(db.iterdump())
        assert all(
            raw not in snapshot for raw in ["test-private-name", "member@example.test", "1234567890"]
        )
    stored = find(device.root, record.owner, data.task_id)
    restored = Checkpoint.restore(device.root, stored)
    assert restored.task == data
    assert restored.state["used"] == ["settings"]
    corrupted = dict(stored, sealed=stored["sealed"][:-1] + bytes([stored["sealed"][-1] ^ 1]))
    with pytest.raises(ClientError, match="校验"):
        Checkpoint.restore(device.root, corrupted)
    restored.save("验证完成", "verified")
    assert not device.keys
    assert find(device.root, record.owner, data.task_id)["sealed"] is None
    with pytest.raises(ClientError):
        ads._load(device.root, device.profile, data.task_id)


class Browser:
    def __init__(self, pages, *, interrupted=False):
        self.pages = iter(pages)
        self.actions = []
        self.reads = []
        self.opens = []
        self.interrupted = interrupted
        self.refreshes = 0

    def send(self, op, **payload):
        if op == "start":
            self.opens.append(payload)
            return {"ok": True, "tab": 3}
        if op == "refresh":
            self.refreshes += 1
            return {"ok": True}
        if op == "policy":
            return {"ok": True}
        assert op == "page"
        params = payload["request"]
        if params["action"] == "read":
            self.reads.append(payload)
            return {"identity": TARGET, "documentId": "doc", "onPolicy": True, **next(self.pages)}
        assert params["mode"] != "check"
        self.actions.append(params)
        if self.interrupted:
            raise Unconfirmed("response lost")
        return {"changed": True}


def flow(device, record, browser):
    now = [1000.0]
    return Flow(
        record,
        browser,
        lambda stage, msg: None,
        lambda: False,
        clock=lambda: now[0],
        sleep=lambda sec: now.__setitem__(0, now[0] + sec),
    )


def editable_record(device, task, *steps):
    nodes = [{"id": "trigger", "label": "trigger", "data": {"type": "manual"}}]
    nodes.extend(
        {"id": f"node-{i}", "label": label, "data": data} for i, (label, data) in enumerate(steps)
    )
    ids = [node["id"] for node in nodes]
    edges = [
        {"source": a, "target": b, "sourceHandle": f"{a}-output-1", "targetHandle": f"{b}-input-1"}
        for a, b in zip(ids, ids[1:])
    ]
    graph = normalize_graph({"schemaVersion": 2, "nodes": nodes[::-1], "edges": edges[::-1]})
    record = Checkpoint(device.root, device.profile.device_id, task, "1.2.4", graph, True)
    record.begin()
    return record


SIGNUP_CHOOSER = {"stage": "accounts", "error": "identity-ambiguous", "onPolicy": False}


@pytest.mark.parametrize("editable", [False, True])
def test_first_signup_waits_for_business_page_and_never_selects_existing_account(device, editable):
    task = request("create", cid="", website_url="example.test")
    node = ("ads-action", {"control": "business.website", "label": "Website URL"})
    record = (
        editable_record(device, task, node) if editable else ads._new(device.root, device.profile, task)
    )
    business = {"stage": "business", "documentId": "business", "onPolicy": False}
    browser = Browser(
        [
            SIGNUP_CHOOSER,
            {"stage": "loading", "onPolicy": False},
            {**business, "error": "identity-missing"},
            business,
            business,
            {"stage": "verified", "verification": "verified"},
        ]
    )
    assert flow(device, record, browser).run()[0] == ("completed" if editable else "verified")
    assert len(browser.opens) == 1 and record.state["tab"] == 3
    assert [(a["action"], a["expectedStage"]) for a in browser.actions] == [("advance", "business")]
    for read in browser.reads[1:4]:
        assert read["request"]["probeOnly"] is True and read["allow_login"] is False
        assert "website_url" not in read["request"]["params"]
    assert browser.reads[4]["documentId"] == "business"


def test_first_signup_wait_has_one_deadline_across_chooser_and_loading(device):
    record = ads._new(device.root, device.profile, request("create", website_url="example.test"))
    browser = Browser(
        cycle(
            [
                SIGNUP_CHOOSER,
                {"stage": "loading", "onPolicy": False},
                {"stage": "accounts", "documentId": "reloaded", "onPolicy": False},
            ]
        )
    )
    run = flow(device, record, browser)
    start = run.clock()
    with pytest.raises(Pause, match="商家资料的页面超时"):
        run.run()
    assert run.clock() - start == SIGNUP_ENTRY_WAIT_SECONDS
    assert not browser.actions and len(browser.opens) == 1 and record.state["tab"] == 3


@pytest.mark.parametrize(
    "landing",
    [
        {"stage": "workspace"},
        {"stage": "business", "error": "identity-mismatch"},
        {"stage": "manual", "error": "sign-in", "loginTab": 3},
    ],
)
def test_first_signup_does_not_act_on_an_unexpected_redirect(device, landing):
    record = ads._new(device.root, device.profile, request("create", website_url="example.test"))
    browser = Browser([SIGNUP_CHOOSER, {"onPolicy": False, **landing}])
    with pytest.raises(Pause):
        flow(device, record, browser).run()
    assert not browser.actions and len(browser.reads) == 2


def test_first_signup_wait_does_not_override_an_unconfirmed_submission(device):
    record = ads._new(device.root, device.profile, request("create", website_url="example.test"))
    record.state.update(tab=3, pending="billing.submit", used=["billing.submit"])
    browser = Browser([SIGNUP_CHOOSER])
    with pytest.raises(Unconfirmed, match="无明确回执"):
        flow(device, record, browser).run()
    assert not browser.actions and len(browser.reads) == 1
    assert record.state["pending"] == "billing.submit"


def test_resume_can_still_select_its_exact_existing_account(device):
    record = ads._new(device.root, device.profile, request())
    browser = Browser([{"stage": "accounts"}, {"stage": "verified"}])
    assert flow(device, record, browser).run()[0] == "verified"
    assert [action["action"] for action in browser.actions] == ["select-account"]


def test_editable_actions_follow_links_and_stop_at_last_step(device):
    first = {"control": "business.website", "label": "Website URL"}
    second = {"control": "business.next", "label": "Continue"}
    record = editable_record(
        device, request(website_url="example.test"), ("ads-action", first), ("ads-action", second)
    )
    business = {"stage": "business"}
    browser = Browser([business, {**business, "needs": "website_url"}, business, business, business])
    assert flow(device, record, browser).run()[0] == "completed"
    assert [action["operation"] for action in browser.actions] == [first, second]
    assert "selectors" not in browser.actions[0]
    assert browser.actions[1]["selectors"] == {"business.website": "Website URL"}
    assert [read["request"].get("probeOnly", False) for read in browser.reads] == [
        True,
        False,
        False,
        True,
        False,
    ]
    assert browser.reads[1]["documentId"] == "doc"
    assert browser.reads[1]["request"]["params"] == TARGET
    assert browser.reads[2]["request"]["params"]["website_url"] == "https://example.test/"
    assert record.state["graph_cursor"] == 2
    assert "graph_pending" not in record.state


def test_editable_builtin_overrides_reach_only_the_matched_scope(device):
    controls = {"business.website": "Website URL"}
    record = editable_record(
        device,
        request(website_url="example.test"),
        ("ads-target", {}),
        ("ads-business", {"actions": controls}),
    )
    business = {"stage": "business"}
    browser = Browser([business, business, {"stage": "settings"}])
    assert flow(device, record, browser).run()[0] == "completed"
    assert [action["selectors"] for action in browser.actions] == [controls]
    assert browser.reads[1]["request"]["selectors"] == controls
    assert browser.reads[2]["request"]["params"] == TARGET


def test_editable_last_billing_step_can_end_at_confirmed_creation_receipt(device):
    record = editable_record(device, request(), ("ads-billing", {}))
    receipt = {"stage": "created", "account": "created"}
    browser = Browser([receipt, receipt])
    assert flow(device, record, browser).run()[0] == "completed"
    assert record.snapshot["account"] == "created"
    assert record.state["created"] and record.state["graph_cursor"] == 1
    assert not browser.actions


def test_editable_reordered_steps_pause_before_any_detail_or_advance(device):
    record = editable_record(device, request(), ("ads-settings", {}), ("ads-business", {}))
    browser = Browser([{"stage": "business"}])
    with pytest.raises(Pause, match="执行顺序"):
        flow(device, record, browser).run()
    assert not browser.actions
    assert [read["request"] for read in browser.reads] == [
        {"action": "read", "mode": "resume", "params": TARGET, "probeOnly": True}
    ]


@pytest.mark.parametrize("stage", ["billing", "payment", "identity"])
def test_editable_omitted_sensitive_scope_never_sends_its_materials(device, stage):
    record = editable_record(
        device,
        request(billing={"name": "private"}, identity={"full_name": "private"}),
        ("ads-target", {}),
        ("ads-review", {}),
    )
    browser = Browser([{"stage": stage}])
    with pytest.raises(Pause, match="执行顺序"):
        flow(device, record, browser).run()
    assert not browser.actions
    assert [read["request"]["params"] for read in browser.reads] == [TARGET]


def test_editable_explicit_fill_recovers_from_readback_without_replay(device):
    operation = {"control": "business.website", "label": "Website URL"}
    business = {"stage": "business"}
    record = editable_record(device, request(website_url="example.test"), ("ads-action", operation))
    browser = Browser([business, business], interrupted=True)
    with pytest.raises(Unconfirmed):
        flow(device, record, browser).run()
    assert len(browser.actions) == 1
    restored = Checkpoint.restore(device.root, find(device.root, record.owner, record.task.task_id))
    assert restored.state["graph_pending"] == "node-0"
    browser = Browser([business, business])
    with pytest.raises(Unconfirmed, match="阻止重复执行"):
        flow(device, restored, browser).run()
    assert not browser.actions
    browser = Browser([business, {**business, "operationDone": True}])
    assert flow(device, restored, browser).run()[0] == "completed"
    assert not browser.actions and "graph_pending" not in restored.state


def test_editable_check_uses_only_read_only_classification(device):
    record = editable_record(
        device,
        request("check"),
        ("ads-action", {"control": "business.website", "label": "Website URL"}),
    )
    browser = Browser([{"stage": "verification", "verification": "required"}])
    assert flow(device, record, browser).run()[0] == "completed"
    assert [read["request"] for read in browser.reads] == [
        {"action": "read", "mode": "check", "params": TARGET, "probeOnly": True}
    ]
    assert not browser.actions


def test_editable_payment_frame_material_is_bound_to_observed_document(device):
    record = editable_record(
        device,
        request(billing={"card_number": "4111111111111111", "expiry": "12/99", "cvv": "123"}),
        ("ads-billing", {}),
    )
    payment = {"stage": "payment", "paymentDocument": "frame"}
    browser = Browser(
        [
            payment,
            {**payment, "needs": "billing"},
            {"stage": "loading", "error": "page-changed"},
            {"stage": "manual"},
        ]
    )
    with pytest.raises(Pause):
        flow(device, record, browser).run()
    assert not browser.actions
    detail = browser.reads[2]
    assert (detail["documentId"], detail["paymentDocument"]) == ("doc", "frame")
    assert detail["request"]["params"]["billing"]["card_number"] == "4111111111111111"
    assert all(
        "billing" not in read["request"]["params"] for read in [*browser.reads[:2], browser.reads[3]]
    )


def test_editable_builtin_payment_still_requires_exact_grant_and_persists_intent(device):
    record = editable_record(
        device, request(actions=["pay"]), ("ads-verification", {}), ("ads-review", {})
    )
    payment = {"stage": "pay", "required": "pay", "actionId": "pay", "amount": "2.51", "currency": "USD"}
    browser = Browser([{"stage": "pay"}, payment])
    with pytest.raises(Pause, match="金额或币种"):
        flow(device, record, browser).run()
    assert not browser.actions
    granted = {**payment, "amount": "2.50"}
    browser = Browser([{"stage": "pay"}, granted], interrupted=True)
    with pytest.raises(Unconfirmed):
        flow(device, record, browser).run()
    assert [action["permit"] for action in browser.actions] == ["pay"]
    restored = Checkpoint.restore(device.root, find(device.root, record.owner, record.task.task_id))
    assert restored.state["pending"] == "pay"
    assert restored.state["used"] == ["pay"]
    receipt = {"stage": "receipt", "amount": "2.50", "currency": "USD"}
    browser = Browser([receipt, receipt, {"stage": "verified"}])
    assert flow(device, restored, browser).run()[0] == "verified"
    assert all("permit" not in action for action in browser.actions)


@pytest.mark.parametrize(
    "page,actions",
    [
        (
            {"stage": "pay", "required": "pay", "actionId": "pay", "amount": "2.51", "currency": "USD"},
            ["pay"],
        ),
        (
            {"stage": "pay", "required": "pay", "actionId": "pay", "amount": "2.50", "currency": "EUR"},
            ["pay"],
        ),
        ({"stage": "terms", "required": "terms", "actionId": "terms"}, []),
        (
            {"stage": "identity", "required": "submit_identity", "actionId": "unknown"},
            ["submit_identity"],
        ),
        ({"stage": "settings", "identity": dict(TARGET, cid="1111111111")}, ["settings"]),
        (
            {
                "stage": "billing",
                "required": "submit_billing",
                "actionId": "billing.submit",
                "acceptsTerms": True,
            },
            ["submit_billing"],
        ),
    ],
)
def test_no_action_without_exact_authorization(device, page, actions):
    record = ads._new(device.root, device.profile, request(actions=actions))
    browser = Browser([page])
    with pytest.raises(Pause):
        flow(device, record, browser).run()
    assert not browser.actions


def test_payment_intent_survives_disconnect_and_cannot_be_replayed(device):
    record = ads._new(device.root, device.profile, request(actions=["pay"]))
    pay = {"stage": "pay", "required": "pay", "actionId": "pay", "amount": "2.50", "currency": "USD"}
    browser = Browser([pay], interrupted=True)
    with pytest.raises(Unconfirmed):
        flow(device, record, browser).run()
    assert len(browser.actions) == 1
    restored = ads._load(device.root, device.profile, record.task.task_id)
    assert restored.state["pending"] == "pay"
    browser = Browser([pay] * 100)
    with pytest.raises(Unconfirmed):
        flow(device, restored, browser).run()
    assert not browser.actions
    browser = Browser(
        [
            {"stage": "receipt", "amount": "2.50", "currency": "USD"},
            {"stage": "verified", "verification": "verified"},
        ]
    )
    assert flow(device, restored, browser).run()[0] == "verified"
    assert not any(action.get("permit") for action in browser.actions)


def test_billing_profile_accepts_the_new_add_payment_receipt(device):
    record = ads._new(device.root, device.profile, request(actions=["submit_billing"]))
    active = flow(device, record, Browser([]))
    record.state["pending"] = "billing.profile"
    assert not active._acknowledge({"stage": "billing"})
    assert not active._acknowledge({"stage": "billing", "profileCreated": True, "error": "page-changed"})
    assert record.state["pending"] == "billing.profile"
    assert active._acknowledge({"stage": "billing", "profileCreated": True})
    assert "pending" not in record.state


def test_flow_accepts_only_equivalent_gmail_and_exact_customer_id(device):
    record = ads._new(device.root, device.profile, request(email="Mem.ber+tag@googlemail.com"))
    active = flow(device, record, Browser([]))
    active._verify({"identity": dict(TARGET, email="member+tag@gmail.com")})
    assert active.bound
    for identity in (
        dict(TARGET, email="member@gmail.com"),
        dict(TARGET, email="member+tag@example.test"),
        dict(TARGET, email="member+tag@gmail.com", cid="9876543210"),
    ):
        with pytest.raises(Pause, match="当前账号与任务目标不符"):
            active._verify({"identity": identity})


def test_five_minute_deadline_reduces_data_and_allows_only_later_status_read(device):
    record = ads._new(
        device.root, device.profile, request(actions=["terms"], identity={"city": "test city"})
    )
    pending = {"stage": "reviewing", "verification": "reviewing"}
    browser = Browser([pending] * 40)
    status, message = flow(device, record, browser).run()
    assert status == "reviewing"
    assert record.state["review_until"] == 1300
    assert 18 <= browser.refreshes <= 20
    assert not browser.actions
    record.state["query_later"] = True
    record.save(message, status)
    restored = ads._load(device.root, device.profile, record.task.task_id)
    assert restored.task.params == TARGET
    assert restored.task.authorization == {"actions": []}
    browser = Browser([pending, {"stage": "verified"}])
    assert flow(device, restored, browser).run()[0] == "verified"
    assert browser.refreshes == 1
    assert not browser.actions


def test_client_public_entry_uses_read_only_and_sanitized_history(device, monkeypatch):
    browser = Browser(
        [
            {"stage": "workspace", "account": "existing"},
            {"stage": "verification", "verification": "required"},
        ]
    )
    closed = []
    hub = SimpleNamespace(close=lambda code, expected: closed.append(code))

    @contextmanager
    def session(hub, code, *, resume_marker=None, expected_team=None, **options):
        yield browser, SimpleNamespace(group_code=expected_team or "", marker="launch")

    monkeypatch.setattr(ads.ads_browser, "session", session)
    result = ads.execute(device.root, request("check"), hub=hub)
    assert result["status"] == "completed" and result["verification"] == "required"
    assert closed == ["10001"] and not browser.actions
    assert ads.history(device.root)[0]["task_id"] == "local-01"
    with closing(storage._read(device.root)) as db:
        raw = "".join(r["body"] for r in db.execute("SELECT body FROM task_events"))
        assert "ads_target" in raw and "ads_verification" in raw
        assert all(x not in raw for x in ['"10001"', "local-01", TARGET["email"], TARGET["cid"]])


def test_editor_uses_current_catalog_and_only_executes_explicit_read_only_job(device, monkeypatch):
    device.catalog["role"] = "admin"
    replies = []

    class Draft(Browser):
        sent = False

        def send(self, op, **payload):
            if op == "admin":
                source = payload["source"]
                assert source["version"] == "1.2.3"
                assert set(source) == {"version", "digest", "nodeIds", "intervalSeconds"}
                assert source["digest"] == graph_digest(device.graph)
                return {"editor": 17, "digest": source["digest"]}
            if op == "take":
                if self.sent:
                    return {"closed": True}
                self.sent = True
                task = asdict(request("check"))
                job = {"graph": device.graph, "source": "form", "task": task}
                return {"job": job, "connectionId": "connection"}
            if op == "notify":
                assert payload["connectionId"] == "connection"
                if payload.get("value"):
                    replies.append(payload["value"])
                return {"connected": True}
            return super().send(op, **payload)

    browser = Draft([{"stage": "verified", "verification": "verified"}])

    @contextmanager
    def session(hub, environment, **kwargs):
        with hub.workflow(environment):
            yield browser, SimpleNamespace(marker="local", group_code="")

    monkeypatch.setattr(ads.ads_browser, "session", session)
    ads.open_editor(device.root, "10001")
    assert replies[-1].get("done") and not browser.actions
    (result,) = ads.history(device.root)
    assert result["status"] == "verified" and result["version"] == ads.DRAFT_VERSION
    assert len(browser.opens) == 1 and browser.opens[0]["mode"] == "check"


def test_batch_keeps_queued_input_when_reviews_hold_slots(device, monkeypatch):
    from client.storage import Hold

    def run(attempt, profile, progress, stop, hub):
        record = attempt.record
        storage.set_hold(device.root, Hold("group", record.task.environment, "marker"))
        return attempt.finish("reviewing", "审核中")

    monkeypatch.setattr(ads, "_launch", run)
    first = request("check")
    second = replace(first, task_id="local-02")
    results = ads.run_batch(device.root, [first, second], lambda _: None, lambda: False, limit=1)
    assert [r["status"] for r in results] == ["reviewing", "paused"]
    assert results[1]["stage"] == "queue"
    assert ads._load(device.root, device.profile, second.task_id).task == second
    with pytest.raises(ClientError, match="重复"):
        ads.run_batch(device.root, [first, second], lambda _: None, lambda: False)


def test_form_keeps_selected_team_on_launch_and_resume(device, monkeypatch):
    from test_client_ui import settle

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from client.hubstudio.api import Row
    from client.tasks import journal
    from client.tasks.resources import Sample
    from client.ui import Page, Window
    from client.ui.ads import EnvironmentSource

    app = QApplication.instance() or QApplication(["ads-team"])
    window = Window(device.root)
    mock_environment_pages(window, monkeypatch, lambda **_: [])
    monkeypatch.setattr(ads.ads_browser.bundle, "prepare", lambda _: device.root)
    monkeypatch.setattr(window.monitor, "read", lambda **kw: Sample(5, 4096, 8192))
    monkeypatch.setattr(journal, "flush", lambda *_: 0)
    calls = []

    def switched(path, body, **kwargs):
        calls.append(path)
        assert path == "env/list" and body["containerCodes"] == ["10001"]
        return {"list": [{"containerCode": "10001", "groupCode": "other-team"}], "total": 1}

    monkeypatch.setattr(window.hub.api, "_request", switched)
    window.hub.api.groups["10001"] = "other-team"
    try:
        window.show_page(Page.ADS)
        settle(app, window)
        view = window.ads
        row = Row("10001", "搜索结果", "已关闭", "", "打开", team="selected-team")
        view.env_source.setCurrentIndex(EnvironmentSource.EXISTING)
        assert view.env.select_row(row)
        view.task_id.setText("local-01")
        view.mode.setCurrentIndex(view.mode.findData("check"))
        view.email.setText(TARGET["email"])
        assert view.run.isEnabled()
        view.run.click()
        settle(app, window)
        [result] = ads.history(device.root)
        assert result["status"] == "paused" and "团队已切换" in result["message"]
        assert "selected-team" not in str(result)
        assert window.hub.api.groups == {"10001": "other-team"}
        restarted = Environments(device.root)
        monkeypatch.setattr(restarted.api, "_request", switched)
        resumed = ads.resume(device.root, "local-01", hub=restarted)
        assert resumed["status"] == "paused" and "团队已切换" in resumed["message"]
        assert calls == ["env/list", "env/list"] and not storage.holds(device.root)
    finally:
        window.shutdown()
        window.close()


def test_desktop_members_and_admin_see_their_own_controls(device, monkeypatch):
    from test_client_ui import settle

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from client.hubstudio.api import Row
    from client.ui import Window

    app = QApplication.instance() or QApplication(["ads-ui"])
    window = Window(device.root)
    try:
        mock_environment_pages(
            window, monkeypatch, lambda **_: [Row("10001", "测试", "已关闭", "", "打开")]
        )
        window.show()
        window.show_page(5)
        settle(app, window)
        view = window.ads
        assert view.version == "1.2.3"
        assert view.editor.isHidden()
        assert view.mode.currentData() == "create"
        assert view.creating and view.run.text() == "新建并执行"
        view.choose_environment("10001")
        view.task_id.setText("local-01")
        view.email.setText(TARGET["email"])
        view.mode.setCurrentIndex(view.mode.findData("check"))
        assert view._request() == [request("check", cid="")]
        device.catalog["role"] = "admin"
        view.sync_button.click()
        settle(app, window)
        assert view.editor.isVisible()
        view.mode.setCurrentIndex(view.mode.findData("create"))
        view.website.setText("test.com")
        view.groups["billing"]["name"].setText("holder")
        assert view.amount.text() == "50" and view.amount.isEnabled()
        [initial] = view._request()
        assert initial.authorization == {
            "actions": list(ads_inputs.ACTIONS),
            "amount": "50.00",
            "currency": "USD",
        }
        assert initial.params["identity"] == {
            "full_name": "holder",
            "document_type": "drivers_license",
            "manages_others": False,
            "payer_self": True,
            "eu_political": False,
        }
        view.toggle_grants.click()
        assert view._request()[0].authorization == {"actions": []}
        assert not view.amount.isEnabled()
        view.toggle_grants.click()
        assert view._request()[0] == initial
        view.toggle_grants.click()
        view.grants["pay"].setChecked(True)
        view.amount.setText("2.50")
        [task] = view._request()
        assert task.params["billing"] == {"name": "holder"}
        assert task.authorization == {"actions": ["pay"], "amount": "2.50", "currency": "USD"}
        view.clear_button.click()
        assert view.amount.text() == "50" and all(item.isChecked() for item in view.grants.values())
        assert not view.groups["billing"]["name"].text()
    finally:
        window.shutdown()
        window.close()


def test_admin_can_debug_by_environment_id_when_list_is_unavailable(device, monkeypatch):
    from test_client_ui import settle

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QInputDialog

    from client.ui import Page, Window
    from client.ui.ads import EnvironmentSource

    device.catalog["role"] = "admin"
    ads_catalog.sync(device.root)
    app = QApplication.instance() or QApplication(["ads-editor"])
    window = Window(device.root)
    calls = []
    answers = iter([("10001", False), ("invalid", True), (" 10001 ", True)])

    def unavailable(**_):
        raise ClientError("Hubstudio 请求超时")

    def open_editor(root, environment, *, expected_team, ready, stop):
        calls.append((root, environment, expected_team))

    mock_environment_pages(window, monkeypatch, unavailable)
    monkeypatch.setattr(QInputDialog, "getText", lambda *_: next(answers))
    monkeypatch.setattr(ads, "open_editor", open_editor)
    try:
        window.show()
        window.show_page(Page.ADS)
        settle(app, window)
        view = window.ads
        view.env_source.setCurrentIndex(EnvironmentSource.EXISTING)
        assert view.editor.isEnabled() and not view.env.currentData()
        assert not view.run.isEnabled()
        view.editor.click()
        assert not calls
        view.editor.click()
        assert not calls and "有效" in view.editor_notice.text()
        view.editor.click()
        settle(app, window)
        assert calls == [(device.root, "10001", "")]
        assert not view.run.isEnabled()
    finally:
        window.shutdown()
        window.close()


@pytest.mark.parametrize("cancel_during", ["permission", "preflight", "launch", "timeout"])
def test_admin_editor_cancel_checks_start_boundary_and_retains_launch_state(
    device, monkeypatch, cancel_during
):
    device.catalog["role"] = "admin"
    cancelled = Event()
    requests = []
    hub = Environments(device.root)
    monkeypatch.setattr(ads, "controller", lambda _: hub)
    monkeypatch.setattr(ads.ads_browser.bundle, "prepare", lambda _: device.root)
    monkeypatch.setattr(
        "client.hubstudio.process_identity", lambda pid, marker: 100.0 if pid == 42 else None
    )

    def sync(_):
        if cancel_during == "permission":
            cancelled.set()
        return ads_catalog.cached(device.root) | {"role": "admin"}

    def handle(request):
        end = request.url.path.rsplit("/", 1)[-1]
        requests.append(end)
        if end == "list":
            data = {"list": [{"containerCode": "10001"}], "total": 1}
        elif end == "all-browser-status":
            if cancel_during == "preflight":
                cancelled.set()
            opened = cancel_during == "launch" and "start" in requests
            data = {
                "containers": [
                    {
                        "containerCode": "10001",
                        "status": 0 if opened else 3,
                        "pid": 42 if opened else None,
                    }
                ]
            }
        else:
            assert end == "start"
            cancelled.set()
            if cancel_during == "timeout":
                raise httpx.ReadTimeout("synthetic lost launch response")
            data = {"containerCode": "10001", "debuggingPort": 12345}
        return httpx.Response(200, json={"code": 0, "data": data})

    ads_catalog.sync(device.root)
    monkeypatch.setattr(ads_catalog, "sync", sync)
    hub.api._transport = httpx.MockTransport(handle)
    error = "请求超时" if cancel_during == "timeout" else "已取消打开"
    with pytest.raises(ClientError, match=error):
        ads.open_editor(device.root, "10001", stop=cancelled.is_set)
    holds = storage.holds(device.root)
    if cancel_during == "permission":
        assert not requests and not holds
    elif cancel_during == "preflight":
        assert requests == ["list", "all-browser-status"] and not holds
    else:
        assert requests == ["list", "all-browser-status", "start", "all-browser-status"]
        assert holds["10001"].state == ("OWNED" if cancel_during == "launch" else "CHECK")


def test_admin_editor_stop_remains_visible_when_form_scrolls(device, monkeypatch):
    from test_client_ui import settle

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QScrollArea

    from client.hubstudio.api import Row
    from client.ui import Page, Window

    device.catalog["role"] = "admin"
    ads_catalog.sync(device.root)
    app = QApplication.instance() or QApplication(["ads-editor-stop"])
    window = Window(device.root)
    entered = Event()
    release = Event()

    def open_editor(root, environment, *, expected_team, ready, stop):
        ready("正在等待 HubStudio 启动浏览器…")
        entered.set()
        assert release.wait(2)
        assert stop()
        ready("这条已排队的进度不应覆盖停止状态")

    rows = [Row("10001", "测试", "已关闭", "", "打开")]
    mock_environment_pages(window, monkeypatch, lambda **_: rows)
    monkeypatch.setattr(ads, "open_editor", open_editor)
    try:
        window.resize(940, 520)
        window.show()
        window.show_page(Page.ADS)
        settle(app, window)
        view = window.ads
        view.choose_environment("10001")
        view.editor.click()
        assert entered.wait(1)
        app.processEvents()
        assert view.editor_stop.isVisible() and view.editor_stop.isEnabled()
        assert "启动浏览器" in view.editor_notice.text() and "已用时" in view.editor_notice.text()
        assert view.form.isEnabled() and not view.run.isEnabled() and not window.login_button.isEnabled()

        area = window._page_widgets[Page.ADS].findChild(QScrollArea)
        scrollbar = area.verticalScrollBar()
        position = view.editor_stop.mapToGlobal(view.editor_stop.rect().topLeft())
        assert scrollbar.maximum() > 0
        scrollbar.setValue(scrollbar.maximum())
        app.processEvents()
        assert view.editor_stop.mapToGlobal(view.editor_stop.rect().topLeft()) == position
        view.editor_stop.click()
        view.editor_progress.emit("已排队的进度")
        app.processEvents()
        assert not view.editor_stop.isEnabled() and "正在结束" in view.editor_notice.text()
        release.set()
        settle(app, window)
        assert view.editor_stop.isHidden() and "调试已结束" in view.editor_notice.text()
    finally:
        release.set()
        window.shutdown()
        window.close()


def test_ads_form_shared_fields_overrides_and_read_only_mode(device, monkeypatch):
    from test_client_ui import settle

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QLineEdit

    from client.hubstudio.api import Row
    from client.ui import Page, Window
    from client.ui.ads import Source

    app = QApplication.instance() or QApplication(["ads-form"])
    window = Window(device.root)
    try:
        rows = [Row("10001", "测试", "已关闭", "", "打开")]
        mock_environment_pages(window, monkeypatch, lambda **_: rows)
        window.show()
        window.show_page(Page.ADS)
        settle(app, window)
        view = window.ads
        view.choose_environment("10001")
        view.email.setText(TARGET["email"])
        view.website.setText("example.test")
        billing = view.groups["billing"]
        identity = view.groups["identity"]
        address = {"street": "Example Street", "state": "CA", "city": "Example City", "zip": "90210"}
        billing["name"].setText("Example Person")
        for key, value in address.items():
            billing[key].setText(value)
        assert not set(ads_inputs.BOOLEAN_FIELDS).intersection(set(billing) | set(identity))
        assert all(
            field.echoMode() == QLineEdit.EchoMode.Normal
            for field in (billing["card_number"], billing["cvv"], identity["ssn"])
        )
        assert billing["name"].isVisible() and identity["dob"].isVisible()
        assert identity["full_name"].isVisible() and identity["street"].isVisible()
        assert not identity["full_name"].isEnabled() and not identity["street"].isEnabled()
        assert identity["full_name"].text() == "Example Person"
        assert identity["street"].text() == address["street"]
        assert view.documents.isVisible() and identity["back"].isEnabled()
        answers = {
            "document_type": "drivers_license",
            "manages_others": False,
            "payer_self": True,
            "eu_political": False,
        }
        [shared] = view._request()
        assert shared.params["billing"] == dict(address, name="Example Person")
        assert shared.params["identity"] == dict(address, full_name="Example Person", **answers)

        view.same_address.click()
        assert identity["street"].isEnabled() and not identity["full_name"].isEnabled()
        identity["city"].setText("Home City")
        assert view._request()[0].params["identity"] == {
            "full_name": "Example Person",
            "city": "Home City",
            **answers,
        }
        view.same_name.click()
        identity["full_name"].setText("Different Person")
        view.same_address.click()
        assert view._request()[0].params["identity"] == dict(
            address, full_name="Different Person", **answers
        )
        view.same_address.click()
        assert identity["city"].text() == "Home City"
        view.same_address.click()
        view.same_name.click()
        billing["name"].setText("Updated Person")
        billing["city"].setText("Updated City")
        [updated] = view._request()
        assert updated.params["identity"]["full_name"] == "Updated Person"
        assert updated.params["identity"]["city"] == "Updated City"
        assert not set(updated.params["billing"]).intersection({"ssn", "full_name", "manages_others"})

        view.grants["pay"].click()
        assert not view.amount.isEnabled()
        view.mode.setCurrentIndex(view.mode.findData("resume"))
        view.sync(rows, True, False)
        assert view._request()[0].authorization == {
            "actions": [key for key in ads_inputs.ACTIONS if key != "pay"]
        }
        view.mode.setCurrentIndex(view.mode.findData("check"))
        assert view.materials.isVisible() and not view.materials.isEnabled()
        assert view.website.isVisible() and not view.website.isEnabled()
        assert view.api_panel.isVisible() and not view.api_panel.isEnabled()
        [readonly] = view._request()
        assert readonly.params == {"email": TARGET["email"], "cid": ""}
        assert readonly.authorization == {"actions": []}

        view.source.setCurrentIndex(Source.JSON)
        view.json.setPlainText(
            json.dumps(
                {
                    "task_id": "paste-1",
                    "environment": "10001",
                    "mode": "resume",
                    "params": {"cid": TARGET["cid"], "billing": {"name": "File Owner"}},
                }
            )
        )
        [imported] = view._request()
        assert imported.authorization == {"actions": []} and imported.params["identity"] == {}
        view.source.setCurrentIndex(Source.FORM)
        view.clear_button.click()
        assert view.mode.currentData() == "create" and view.same_name.isChecked()
        assert view.same_address.isChecked() and not identity["city"].text()
        assert not identity["full_name"].text() and view.amount.isEnabled()
        assert identity["document_type"].currentData() == "drivers_license"
        view.mode.setCurrentIndex(view.mode.findData("resume"))
        view.email.setText(TARGET["email"])
        assert view._request()[0].authorization == {
            "actions": list(ads_inputs.ACTIONS),
            "amount": "50.00",
            "currency": "USD",
        }
        document = identity["document_type"]
        document.setCurrentIndex(document.findData("drivers_license"))
        assert identity["front"].isVisible() and identity["back"].isVisible()
        identity["back"].setProperty("selected", "prior-image")
        document.setCurrentIndex(document.findData("passport"))
        assert identity["front"].isEnabled() and identity["back"].isVisible()
        assert not identity["back"].isEnabled()
        assert not identity["back"].property("selected")
    finally:
        window.shutdown()
        window.close()


def test_ads_import_and_steps_share_the_current_accounts_history(device, monkeypatch):
    from test_client_ui import settle

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QFileDialog

    from client.hubstudio.api import Row
    from client.tasks import journal
    from client.tasks.resources import Sample
    from client.ui import Page, Window
    from client.ui.ads import Source

    @contextmanager
    def session(hub, code, *, resume_marker=None, expected_team=None, **options):
        yield (
            Browser([{"stage": "verified", "verification": "verified"}]),
            SimpleNamespace(group_code=expected_team or "", marker="test"),
        )

    path = device.root / "ads.json"
    tasks = [
        dict(task_id=f"verify-{i}", environment="10001", mode="check", params=TARGET) for i in range(2)
    ]
    path.write_text(json.dumps(tasks))
    other = replace(device.profile, device_id=str(uuid4()))
    hidden = journal.enqueue_ads(device.root, other, "99999", "1.0.0")
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a: (str(path), "JSON"))
    monkeypatch.setattr(ads.ads_browser, "session", session)
    monkeypatch.setattr(journal, "flush", lambda *_: 0)
    app = QApplication.instance() or QApplication(["ads-import"])
    window = Window(device.root)
    mock_environment_pages(window, monkeypatch, lambda **_: [Row("10001", "测试", "已关闭", "", "打开")])
    monkeypatch.setattr(window.hub, "close", lambda *args, **kwargs: None)
    monkeypatch.setattr(window.monitor, "read", lambda **kw: Sample(5, 4096, 8192))
    try:
        window.show()
        window.navigation.button(Page.ADS).click()
        settle(app, window)
        view = window.ads
        view.source.setCurrentIndex(Source.FILE)
        view.stats.limit.setValue(3)
        assert journal.get_limit(device.root) == window.limit == 3
        assert not view.run.isEnabled()
        view.select_file.click()
        settle(app, window)
        assert view.preview.rowCount() == 2 and view.run.isEnabled()
        assert view.preview.item(0, 0).text() == "verify-0"
        view.run.click()
        assert view.source.currentIndex() == Source.HISTORY
        assert not view.stats.limit.isEnabled() and not view.run.isVisible()
        settle(app, window)
        assert len(view.records) == 2 and all(row["status"] == "verified" for row in view.records)
        view.table.selectRow(0)
        run_id = view._selected_run()
        owner = device.profile.device_id
        assert view.steps.isEnabled() and journal.timeline(device.root, run_id, ads_owner=owner)
        assert not journal.timeline(device.root, hidden.run_id, ads_owner=owner)
        view.view_log.click()
        viewer = view._log_window
        assert viewer.isVisible() and not viewer.isModal()
        assert viewer.runs.currentData() == run_id and viewer.runs.findData(hidden.run_id) == -1
        assert "读取 Ads 页面" in viewer.log.toPlainText()
        view.view_log.click()
        assert view._log_window is viewer
        assert view.batch_selector.count() == 2
        view.batch_selector.setCurrentIndex(1)
        settle(app, window)
        assert view.table.rowCount() == 2
        assert {event.run_id for _, event in view.attempts} == {r["run_id"] for r in view.records}
        assert not view.proceed.isVisible()
        assert not journal.latest(device.root, hidden.batch_id, ads_owner=owner)
        view.source.setCurrentIndex(Source.JSON)
        view.json.setPlainText(path.read_text())
        assert [r.task_id for r in view._request()] == ["verify-0", "verify-1"]
        view.clear_button.click()
        assert not view.json.toPlainText() and not view.imported and not view.preview.rowCount()
        window.profile = replace(window.profile, token_ref="")
        view.change_profile()
        assert not viewer.isVisible() and not viewer.timer.isActive() and view._log_window is None
        assert not view.view_log.isEnabled()
    finally:
        window.shutdown()
        window.close()


def test_supplement_never_retargets_or_reissues_authorization(device):
    record = ads._new(device.root, device.profile, request(actions=["pay"]))
    record.state.update(cid=TARGET["cid"], used=["pay"])
    record.save("待补充", "paused")
    replacement = request(actions=["pay", "submit_identity"], identity={"city": "sample"})
    with pytest.raises(ClientError, match="CID"):
        ads._supplement(record, replace(replacement, params=dict(replacement.params, cid="1111111111")))
    ads._supplement(record, replacement)
    restored = ads._load(device.root, device.profile, replacement.task_id)
    assert restored.task.params["identity"]["city"] == "sample"
    assert restored.state["used"] == ["pay"]
    browser = Browser(
        [{"stage": "pay", "amount": "2.50", "currency": "USD", "required": "pay", "actionId": "pay"}]
    )
    with pytest.raises(Unconfirmed):
        flow(device, restored, browser).run()
    assert not browser.actions
    restored.state["pending"] = "identity.address"
    with pytest.raises(ClientError, match="待核对"):
        ads._supplement(restored, replacement)


def test_cleanup_retries_without_keeping_the_payload(device, monkeypatch):
    record = ads._new(device.root, device.profile, request())
    with monkeypatch.context() as context:
        context.setattr(vault, "forget", lambda origin, key: False)
        record.save("已完成", "completed")
        assert find(device.root, record.owner, record.task.task_id)["sealed"] is None
        assert len(device.keys) == 1
    assert ads.history(device.root)[0]["status"] == "completed"
    assert not device.keys


def test_review_ignores_stale_document_after_refresh(device):
    record = ads._new(device.root, device.profile, request())
    pending = {"stage": "reviewing", "verification": "reviewing"}

    class Refreshing(Browser):
        def send(self, op, **kwargs):
            result = super().send(op, **kwargs)
            if op == "refresh":
                result["reload"] = True
            return result

    browser = Refreshing([pending, {"stage": "rejected"}, {"stage": "verified", "documentId": "new"}])
    assert flow(device, record, browser).run()[0] == "verified"
    assert browser.refreshes == 1 and not browser.actions


def batch_requests() -> list[ads_inputs.AdsRequest]:
    return [
        replace(request("check"), task_id=f"row-{i}", environment=str(10000 + i)) for i in range(1, 4)
    ]


def test_batch_retains_all_rows_until_explicit_resume(device, monkeypatch):
    rows = batch_requests()
    visits, closed = [], []
    hub = SimpleNamespace(close=lambda code, expected: closed.append(code))
    first = storage.Hold("group", rows[0].environment, "first")

    @contextmanager
    def session(hub, code, *, on_bind, **kwargs):
        visits.append(code)
        if len(visits) == 1:
            assert {r["task_id"] for r in ads.history(device.root)} == {r.task_id for r in rows}
            storage.set_hold(device.root, first)
            on_bind(first.marker)
            yield Browser([{"stage": "manual"}]), first
        else:
            yield Browser([{"stage": "verified"}]), SimpleNamespace(marker="next", group_code="")

    monkeypatch.setattr(ads.ads_browser, "session", session)
    journal.set_limit(device.root, 1)
    results = ads.run_batch(device.root, rows, lambda _: None, lambda: False, hub=hub, limit=1)
    assert visits == ["10001"] and not closed
    assert [r["task_id"] for r in results] == ["row-1", "row-2", "row-3"]
    assert [r["stage"] for r in results] == ["ads_target", "queue", "queue"]
    assert all(r["status"] == "paused" for r in results)
    assert len(device.keys) == 3
    with closing(storage._read(device.root)) as db:
        tasks = db.execute("SELECT * FROM tasks ORDER BY row_number").fetchall()
        assert len({t["batch_id"] for t in tasks}) == 1
        assert [t["row_number"] for t in tasks] == [1, 2, 3] and all(t["finished"] for t in tasks)
        events = [json.loads(row[0]) for row in db.execute("SELECT body FROM task_events")]
        assert len([e for e in events if e["step"] == "finish" and e["failed_step"] == "queue"]) == 2
        assert not any(s in json.dumps(events) for s in ["row-1", TARGET["email"], TARGET["cid"]])
    with pytest.raises(ClientError, match="并发"):
        ads.resume(device.root, "row-2", hub=hub)
    storage.release(device.root, first)
    resumed = ads.resume(device.root, "row-2", hub=hub)
    assert resumed["status"] == "verified" and resumed["attempt"] == 2
    assert resumed["first_run_id"] == results[1]["last_run_id"] != resumed["last_run_id"]
    assert visits == ["10001", "10002"] and closed == ["10002"]
    assert len(device.keys) == 2
    with pytest.raises(ClientError):
        ads.resume(device.root, "row-2", hub=hub)
    assert find(device.root, device.profile.device_id, "row-3")["stage"] == "queue"


def test_resource_gate_keeps_every_task_without_starting_automa(device, monkeypatch):
    from client.tasks.resources import Sample

    monkeypatch.setattr(ads.ads_browser, "session", lambda *a, **kw: pytest.fail("opened browser"))
    monitor = SimpleNamespace(read=lambda: Sample(99, 4096, 8192))
    stats = []
    results = ads.run_batch(
        device.root,
        batch_requests(),
        lambda _: None,
        lambda: False,
        monitor=monitor,
        usage=lambda *args: stats.append(args),
    )
    assert stats == [(0, 3, "cpu")]
    assert len(results) == 3 and len(ads.history(device.root)) == 3
    assert all(row["stage"] == "queue" and "CPU" in row["message"] for row in results)


def test_batch_manual_stop_does_not_lose_or_run_rows(device, monkeypatch):
    monkeypatch.setattr(ads.ads_browser, "session", lambda *a, **kw: pytest.fail("browser opened"))
    rows = batch_requests()
    results = ads.run_batch(device.root, rows, lambda _: None, lambda: True, hub=object())
    assert len(results) == 3 and len(device.keys) == 3
    assert all(r["status"] == "paused" and r["stage"] == "queue" for r in results)
    assert all("批次已暂停" in r["message"] for r in results)
    with pytest.raises(ClientError, match="重复"):
        ads.run_batch(device.root, rows, lambda _: None, lambda: False, hub=object())


def test_new_batch_registration_rolls_back_on_partial_insert(device, monkeypatch):
    insert = Checkpoint.insert

    def fail_second(record, db):
        if record.task.task_id == "row-2":
            raise ClientError("mock insert failure")
        insert(record, db)

    monkeypatch.setattr(Checkpoint, "insert", fail_second)
    monkeypatch.setattr(ads.ads_browser, "session", lambda *a, **kw: pytest.fail("browser opened"))
    with pytest.raises(ClientError, match="mock insert failure"):
        ads.run_batch(device.root, batch_requests(), lambda _: None, lambda: False, hub=object())
    assert not device.keys and not ads.history(device.root)
    with closing(storage._read(device.root)) as db:
        for table in ("tasks", "task_events"):
            assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


def test_preexisting_hold_and_connection_failure_are_visible(device, monkeypatch):
    rows = batch_requests()
    visits = []
    storage.set_hold(device.root, storage.Hold("g", rows[0].environment, "not-owned"))

    @contextmanager
    def session(hub, code, **kwargs):
        visits.append(code)
        if code == "10002":
            raise ClientError("mock connection unavailable")
        yield Browser([{"stage": "verified"}]), SimpleNamespace(marker="test", group_code="")

    monkeypatch.setattr(ads.ads_browser, "session", session)
    hub = SimpleNamespace(close=lambda *a, **kw: None)
    results = ads.run_batch(device.root, rows, lambda _: None, lambda: False, hub=hub, limit=2)
    assert visits == ["10002", "10003"]
    assert [r["stage"] for r in results] == ["queue", "prepare", "ads_review"]
    assert [r["status"] for r in results] == ["paused", "paused", "verified"]
    with closing(storage._read(device.root)) as db:
        latest = db.execute(
            "SELECT body FROM task_events WHERE run_id=? ORDER BY sequence DESC",
            (results[1]["last_run_id"],),
        ).fetchone()
        assert json.loads(latest[0])["error_code"] == "CONNECT"


def test_batch_slots_are_reused_without_overlap_or_result_reordering(device, monkeypatch):
    from threading import Barrier, Lock

    rows = batch_requests()
    rows[2] = replace(rows[2], environment=rows[0].environment)
    rendezvous, guard = Barrier(2), Lock()
    visits, active = [], set()

    @contextmanager
    def session(hub, code, **kwargs):
        with guard:
            assert code not in active
            active.add(code)
            visits.append(code)
            first_round = len(visits) <= 2
        if first_round:
            rendezvous.wait(timeout=10)
        yield Browser([{"stage": "verified"}]), SimpleNamespace(marker="test", group_code="")
        with guard:
            active.remove(code)

    monkeypatch.setattr(ads.ads_browser, "session", session)
    hub = SimpleNamespace(close=lambda *a, **kw: None)
    results = ads.run_batch(device.root, rows, lambda _: None, lambda: False, hub=hub, limit=2)
    assert sorted(visits) == ["10001", "10001", "10002"] and not active
    assert [r["task_id"] for r in results] == [r.task_id for r in rows]
    assert all(r["status"] == "verified" for r in results)


def test_restart_separates_not_started_from_unconfirmed_without_replaying(device):
    rows = batch_requests()[:2]
    records = [
        Checkpoint(
            device.root, device.profile.device_id, task, "1.2.3", device.graph, False, stage="queue"
        )
        for task in rows
    ]
    attempts = ads._register(device.root, device.profile, records, new_batch=True)
    attempts[0].report("prepare")
    records[0].state.update(marker="original", tab=3, pending="billing.submit", used=["billing.submit"])
    records[0].save("interrupted")
    journal.recover(device.root)
    journal.recover(device.root)
    first, second = [find(device.root, device.profile.device_id, task.task_id) for task in rows]
    assert first["status"] == "unknown" and second["status"] == "paused"
    assert second["stage"] == "queue"
    assert Checkpoint.restore(device.root, first).state["pending"] == "billing.submit"
    assert Checkpoint.restore(device.root, second).task == rows[1]
    with closing(storage._read(device.root)) as db:
        assert db.execute("SELECT COUNT(*) FROM tasks WHERE finished=1").fetchone()[0] == 2


@pytest.mark.parametrize("marker, saved_tab", [("original", 7), ("reopened", None)])
def test_resume_sign_in_keeps_the_tab_only_in_the_original_browser(
    device, monkeypatch, marker, saved_tab
):
    task = request("create", website_url="https://example.test/")
    hub = SimpleNamespace(close=lambda code, expected: None)

    def sign_in(op, **data):
        if op == "start":
            assert data["loginTab"] is None
            return {"error": "sign-in", "loginTab": 7}
        assert op == "login" and data["action"] == "read"
        return {"state": "manual"}

    signed_in = Browser([{"stage": "verified"}])
    browsers = iter([(SimpleNamespace(send=sign_in), "original"), (signed_in, marker)])

    @contextmanager
    def session(hub, code, **options):
        browser, instance = next(browsers)
        yield browser, SimpleNamespace(marker=instance, group_code="")

    monkeypatch.setattr(ads.ads_browser, "session", session)
    assert ads.execute(device.root, task, hub=hub)["status"] == "paused"
    assert ads._load(device.root, device.profile, task.task_id).state["login_tab"] == 7

    assert ads.resume(device.root, task.task_id, hub=hub)["status"] == "verified"
    assert signed_in.opens[0]["loginTab"] == saved_tab


def test_resume_pending_requires_original_browser_and_tab(device, monkeypatch):
    task = request(actions=["submit_billing"])
    record = ads._new(device.root, device.profile, task)
    record.state.update(marker="original", tab=3, pending="billing.submit", used=["billing.submit"])
    record.save("interrupted", "unknown")
    closed = []
    hub = SimpleNamespace(close=lambda code, expected: closed.append(code))
    browser = Browser([{"stage": "workspace"}, {"stage": "verified"}])
    marker = "other"

    @contextmanager
    def session(hub, code, *, resume_marker, require_existing, **kwargs):
        assert resume_marker == "original" and require_existing
        yield browser, SimpleNamespace(marker=marker, group_code="")

    monkeypatch.setattr(ads.ads_browser, "session", session)
    assert ads.resume(device.root, task.task_id, hub=hub)["status"] == "unknown"
    assert not browser.opens
    marker = "original"
    sends = []

    def changed_tab(op, **kwargs):
        sends.append(op)
        assert op == "start" and kwargs["tab"] == 3 and kwargs["requireExisting"]
        return {"tab": 99}

    browser.send = changed_tab
    assert ads.resume(device.root, task.task_id, hub=hub)["status"] == "unknown"
    assert sends == ["start"] and not closed
    original = ads._load(device.root, device.profile, task.task_id)
    assert original.state["pending"] == "billing.submit" and original.state["tab"] == 3
    assert original.state["marker"] == "original"
    browser = Browser([{"stage": "workspace"}] * 100)
    with pytest.raises(Unconfirmed):
        flow(device, original, browser).run()
    assert not browser.actions and original.state["pending"] == "billing.submit"
    selection = Browser([{"stage": "accounts"}])
    with pytest.raises(Unconfirmed):
        flow(device, original, selection).run()
    assert not selection.actions and original.state["pending"] == "billing.submit"


@pytest.mark.parametrize(
    "observation",
    [
        {"error": "field-required"},
        {"needs": "billing"},
        {"documentId": "new-document"},
    ],
)
def test_partial_page_cannot_clear_pending_intent(device, observation):
    record = ads._new(device.root, device.profile, request(actions=["settings"]))
    record.state.update(tab=3, pending="settings", used=["settings"])
    record.save("waiting", "unknown")
    browser = Browser([{"stage": "billing", "needs": "billing"}, {"stage": "billing", **observation}])
    with pytest.raises(Pause):
        flow(device, record, browser).run()
    assert not browser.actions
    assert ads._load(device.root, device.profile, record.task.task_id).state["pending"] == "settings"


def test_session_does_not_open_another_instance_for_unknown_submission(device, monkeypatch):
    hub = SimpleNamespace(data_dir=device.root, workflow=lambda _: nullcontext())
    monkeypatch.setattr(ads.ads_browser.bundle, "prepare", lambda _: device.root)
    with pytest.raises(Unconfirmed):
        with ads.ads_browser.session(hub, "10001", resume_marker="original", require_existing=True):
            pytest.fail("must not open")


def test_marker_is_saved_even_if_bridge_initialization_fails(device, monkeypatch):
    task = request("check")
    hold = storage.Hold("g", task.environment, "original")
    hub = SimpleNamespace(data_dir=device.root, workflow=lambda _: nullcontext())

    def opening(code, *, on_open, **kwargs):
        storage.set_hold(device.root, hold)
        on_open()
        assert ads._load(device.root, device.profile, task.task_id).state["marker"] == "original"
        return hold, 1234

    def broken_bridge(*args):
        raise ClientError("mock unavailable")

    hub._open = opening
    monkeypatch.setattr(ads.ads_browser.bundle, "prepare", lambda _: device.root)
    monkeypatch.setattr(ads.ads_browser, "Bridge", broken_bridge)
    result = ads.execute(device.root, task, hub=hub)
    assert result["status"] == "paused"
    assert ads._load(device.root, device.profile, task.task_id).state["marker"] == hold.marker


def test_review_checkpoint_updates_public_mode_and_conflicts_never_pass(device):
    record = ads._new(device.root, device.profile, request())
    browser = Browser([{"stage": "verified", "verification": "required"}])
    with pytest.raises(Pause):
        flow(device, record, browser).run()
    assert not browser.actions
    assert flow(device, record, Browser([{"stage": "reviewing"}] * 40)).run()[0] == "reviewing"
    record.save("review", "reviewing")
    assert ads.history(device.root)[0]["mode"] == "check"
    assert ads._load(device.root, device.profile, record.task.task_id).task.mode == "check"


def test_stop_while_reading_prevents_next_action(device):
    record = ads._new(device.root, device.profile, request(actions=["settings"]))
    paused = False

    class StoppingBrowser(Browser):
        def send(self, op, **payload):
            nonlocal paused
            if op == "page":
                paused = True
            return super().send(op, **payload)

    browser = StoppingBrowser([{"stage": "settings", "required": "settings", "actionId": "settings"}])
    engine = Flow(record, browser, lambda *args: None, lambda: paused)
    with pytest.raises(Pause):
        engine.run()
    assert not browser.actions and "pending" not in record.state


def test_unresolved_row_is_not_hidden_by_newer_history(device):
    record = ads._new(device.root, device.profile, request("check"))
    record.save("等待复核", "unknown")
    with storage.writing(device.root) as db:
        db.executemany(
            """INSERT INTO ads_runs(owner,task_id,environment,mode,version,digest,status,message,updated)
               VALUES (?,?,'1','check','1.2.3','test','completed','done','2099-01-01T00:00:00+00:00')""",
            [(record.owner, f"done-{i}") for i in range(1000)],
        )
    history = ads.history(device.root)
    assert len(history) == 1001 and history[-1]["task_id"] == record.task.task_id


def test_transaction_rollback_preserves_unconfirmed_checkpoint(device, monkeypatch):
    record = ads._new(device.root, device.profile, request("check"))
    (attempt,) = ads._register(device.root, device.profile, [record])
    record.save("待核对", "unknown")

    def no_outbox(*args, **kwargs):
        raise ClientError("fixture outbox conflict")

    monkeypatch.setattr(journal, "save", no_outbox)
    with pytest.raises(ClientError, match="outbox conflict"):
        attempt.finish("verified", "verified")
    row = find(device.root, record.owner, record.task.task_id)
    assert row["status"] == "unknown"
    assert Checkpoint.restore(device.root, row).task == record.task
    assert len(device.keys) == 1


def test_broken_browser_isolated_without_replaying_or_leaking_page_data(device, monkeypatch, caplog):
    rows = batch_requests()
    seen = []

    @contextmanager
    def session(hub, code, **kwargs):
        seen.append(code)
        if code == rows[0].environment:
            raise RuntimeError("sensitive page contents")
        yield Browser([{"stage": "verified"}]), SimpleNamespace(marker="test", group_code="")

    monkeypatch.setattr(ads.ads_browser, "session", session)
    hub = SimpleNamespace(close=lambda *a, **kw: None)
    results = ads.run_batch(device.root, rows, lambda _: None, lambda: False, hub=hub, limit=1)
    assert seen == [task.environment for task in rows]
    assert [row["status"] for row in results] == ["unknown", "verified", "verified"]
    assert "sensitive page contents" not in caplog.text + json.dumps(results)
    assert len(device.keys) == 1


def test_nonprogressing_accepted_click_is_bounded_by_observed_page(device):
    record = ads._new(device.root, device.profile, request())
    browser = Browser([{"stage": "business", "documentId": "doc"}] * 250)
    # Timeout no longer pauses or disconnects: it keeps polling beyond the old
    # 50-action budget until the finite mock runs out of replies.
    with pytest.raises(StopIteration):
        flow(device, record, browser).run()
    assert len(browser.actions) > 50


def test_pending_receipt_deadline_ignores_document_refresh(device):
    record = ads._new(device.root, device.profile, request())
    record.state.update(tab=3, pending="payment.card", used=["payment.card"])
    record.save("Mock lost reply", "unknown")
    browser = Browser([{"stage": "payment", "documentId": str(i)} for i in range(180)])
    with pytest.raises((Pause, Unconfirmed)):
        flow(device, record, browser).run()
    assert not browser.actions
    assert record.state["pending"] == "payment.card"


def test_terms_resume_requires_original_tab(device):
    original = Browser([{"stage": "terms", "manualTerms": True}])
    record = ads._new(device.root, device.profile, request(actions=["terms"]))
    with pytest.raises(Pause, match="条款"):
        flow(device, record, original).run()
    assert record.state["tab"] == 3 and record.state.get("manual_terms") is True
    assert not original.actions
    record.save("Simulated manual handoff", "paused")
    restored = ads._load(device.root, device.profile, record.task.task_id)

    class ReplacedTab(Browser):
        def send(self, op, **data):
            if op == "start":
                self.opens.append(data)
                return {"ok": True, "tab": 4}
            return super().send(op, **data)

    other = ReplacedTab([{"stage": "verified", "verification": "verified"}])
    with pytest.raises((Pause, Unconfirmed)):
        flow(device, restored, other).run()
    assert restored.state["tab"] == 3 and not other.actions


@pytest.mark.parametrize("back_to", ["business", "accounts"])
def test_terms_back_navigation_keeps_human_gate(device, back_to):
    record = ads._new(device.root, device.profile, request(actions=["terms"]))
    original = Browser([{"stage": "terms", "manualTerms": True, "onPolicy": False}])
    with pytest.raises(Pause, match="条款"):
        flow(device, record, original).run()
    record.save("waiting for confirmation", "paused")
    restored = ads._load(device.root, device.profile, record.task.task_id)
    second = Browser([{"stage": back_to, "onPolicy": False}] * 100)
    with pytest.raises((Pause, Unconfirmed)):
        flow(device, restored, second).run()
    assert not second.actions and restored.state.get("manual_terms")


def test_workspace_notifications_do_not_extend_wait(device):
    record = ads._new(device.root, device.profile, request())
    pages = [
        {"stage": "workspace", "onPolicy": False, "progressKey": "11aabbcc"},
        {"stage": "workspace", "onPolicy": False, "progressKey": "22aabbcc"},
    ] * 130
    browser = Browser(pages)
    run = flow(device, record, browser)
    start = run.clock()
    with pytest.raises((Pause, Unconfirmed)):
        run.run()
    assert not browser.actions
    assert run.clock() - start <= 47


def test_two_state_progress_cycle_is_bounded(device):
    record = ads._new(device.root, device.profile, request(website_url="example.test"))
    pages = [
        {"stage": "business", "onPolicy": False, "progressKey": ("11aabbcc" if i % 2 else "22aabbcc")}
        for i in range(260)
    ]
    browser = Browser(pages)
    with pytest.raises(StopIteration):
        flow(device, record, browser).run()
    assert len(browser.actions) > 50


def test_pending_receipt_deadline_covers_loading(device):
    from client.ads_flow import RECEIPT_WAIT_SECONDS

    record = ads._new(device.root, device.profile, request())
    record.state.update(tab=3, pending="payment.card", used=["payment.card"])
    record.save("Mock lost reply", "unknown")
    pages = [{"stage": "payment"}] * 60 + [{"stage": "billing"}] + [{"stage": "loading"}] * 200
    browser = Browser(pages)
    run = flow(device, record, browser)
    start = run.clock()
    with pytest.raises((Pause, Unconfirmed)):
        run.run()
    assert not browser.actions and record.state.get("pending") == "payment.card"
    assert run.clock() - start <= RECEIPT_WAIT_SECONDS + 1
