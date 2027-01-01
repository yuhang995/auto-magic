"""Opt-in Ads API continuation. Persist the destination and each intent before a click."""

from __future__ import annotations

import re
import secrets
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any, Protocol

from contracts.tasks import Step, TaskStatus

from .ads_flow import Pause
from .ads_inputs import API_ACTIONS
from .ads_state import Checkpoint
from .workflows.transport import Unconfirmed

PAGE_SECONDS = 45
REVIEW_CHECKS = 8
REVIEW_INTERVAL = 30
ACTIONS = {
    "create": "create_project",
    "enable": "enable_api",
    "apply": "apply_explorer",
    "service": "create_service_account",
    "invite": "add_service_account_user",
}
SERVICE_ACCOUNT_ID = "google-ads-api"
SERVICE_ACCOUNT_GRANTS = frozenset({"create_service_account", "add_service_account_user"})


def service_account_email(project: str) -> str:
    """Cloud derives the service-account address from its deterministic ID and project ID."""
    return f"{SERVICE_ACCOUNT_ID}@{project}.iam.gserviceaccount.com"
ERRORS = {
    "mismatch": "账号、项目或原页面已变化，请核对原任务。",
    "missing": "原任务标签页已关闭，已停止接管。",
    "manual": "请本人在原窗口处理登录、条款或验证，再从原任务继续，不要重复申请。",
    "select-account": "请在原浏览器选定目标 Ads 账号，再从原任务继续。",
    "permissions": "无法确认管理员或 Cloud 项目权限，请在原账号核对。",
    "existing": "账号已有服务账号，请先核对现有接入关系。",
}
OUTCOMES: dict[str, tuple[TaskStatus, str]] = {
    "disabled": ("api_disabled", "当前项目尚未启用 Google Ads API。"),
    "test": ("api_test", "当前仅有测试权限，未提交申请。"),
    "pending": ("api_pending", "Explorer 正在审核，稍后可从原记录只读复查。"),
    "approved": ("api_approved", "已核实当前项目具备 API 访问权限，尚未核对 GMC 授权。"),
    "denied": ("api_denied", "已确认 Explorer 申请未获批准，未重新申请。"),
}


class ApiBridge(Protocol):
    def send(self, op: str, **data: Any) -> dict[str, Any]: ...


def remember_plan(record: Checkpoint) -> None:
    """Keep API grants separate from the reduced read-only Ads review payload."""
    task = record.task
    if task.mode in {"create", "resume"} and task.params.get("api_project"):
        record.state["api_plan"] = {
            "email": task.params["email"],
            "api_project": task.params["api_project"],
            "actions": [key for key in task.authorization["actions"] if key in API_ACTIONS],
        }


def activate_plan(record: Checkpoint) -> None:
    plan = record.state["api_plan"]
    cid = record.state.get("cid") or record.task.params["cid"]
    if not cid or any(
        record.state.get(k)
        for k in ("pending", "graph_pending", "awaiting_person", "manual_terms", "manual_payment")
    ):
        raise Unconfirmed("未能确认开户结果或目标 CID，未开始 API 作业。")
    record.task = replace(
        record.task,
        mode="api",
        params={"email": plan["email"], "cid": cid, "api_project": plan["api_project"]},
        authorization={"actions": plan["actions"]},
    )
    record.state.pop("api_plan")
    record.snapshot.pop("api_planned", None)
    record.snapshot.pop("can_supplement", None)
    record.state.pop("review_origin", None)
    record.state.pop("review_website", None)
    record.state.pop("review_until", None)
    record.state.pop("query_later", None)
    record.state["api_continuation"] = True
    record.save("开户验证已通过，保留原环境进入 Ads API 接入。")


class ApiFlow:
    def __init__(
        self,
        record: Checkpoint,
        bridge: ApiBridge,
        progress: Callable[[Step, str], None],
        stop: Callable[[], bool],
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.record = record
        self.bridge = bridge
        self.progress = progress
        self.stop = stop
        self.clock = clock
        self.sleep = sleep
        self.state = record.state
        self.job: dict[str, Any] = self.state.setdefault("api_job", {})
        self.grants = set(record.task.authorization["actions"])
        self.target: dict[str, str] = {}
        self.admin_id = ""
        self._settle_until = 0.0

    def _check(self) -> None:
        if self.stop():
            raise Pause("API 任务已暂停，请从原记录继续。")

    def _wait(self, seconds: float) -> None:
        until = self.clock() + seconds
        while self.clock() < until:
            self._check()
            self.sleep(max(0.0, min(0.5, until - self.clock())))

    def _progress(self, message: str) -> None:
        self.record.stage = "ads_api"
        self.record.save(message)
        self.progress("ads_api", message)

    def _dispatch(self, action: str, screen: str = "", document: str = "") -> dict[str, Any]:
        """Send exactly one request to the extension and classify its reply."""
        result = self.bridge.send(
            "api",
            action=action,
            target=self.target,
            resolveAccount=action == "users" and not self.record.task.params["cid"],
            tab=self.state.get("tab"),
            cloudTab=self.job.get("tab"),
            screen=screen,
            documentId=document,
            adminId=self.admin_id,
        )
        state = result.get("state")
        if not isinstance(state, str) or result.get("error"):
            raise Unconfirmed("扩展未返回有效的 API 状态。")
        # The new tab ID can exist before webNavigation exposes its first document.
        # Only retry reads on the very same recorded tab, never open a replacement.
        if state == "opened":
            self._settle_until = self.clock() + 6
        if state == "missing" and action in {"users", "read"} and self.clock() < self._settle_until:
            return {"state": "loading"}
        if state in ERRORS:
            raise Pause(ERRORS[state])
        return result

    def _send(self, action: str, screen: str = "", document: str = "") -> dict[str, Any]:
        self._check()
        return self._dispatch(action, screen, document)

    def _bind(self, record: dict[str, Any], tab: int | None) -> None:
        if type(tab) is not int or tab <= 0 or record.get("tab", tab) != tab:
            raise Unconfirmed("原作业标签页不一致，已暂停。")
        if "tab" not in record:
            record["tab"] = tab
            self.record.save("已记录 API 原任务标签页。")

    def _admin(self) -> None:
        if (self.job.get("tab") or self.state.get("api_continuation")) and not self.state.get("tab"):
            raise Unconfirmed("原 Ads 标签页已丢失。")
        end = self.clock() + PAGE_SECONDS
        while self.clock() < end:
            reply = self._send("users")
            if reply["state"] in {"admin", "opened"}:
                self._bind(self.state, reply.get("tab"))
                if "cid" in reply or (reply["state"] == "admin" and not self.target["cid"]):
                    cid = reply.get("cid")
                    if not isinstance(cid, str) or not re.fullmatch(r"[0-9]{10}", cid):
                        raise Pause("未能核实当前 Ads 客户编号，已保留原页面。")
                    if self.target["cid"] and self.target["cid"] != cid:
                        raise Pause(ERRORS["mismatch"])
                    if not self.target["cid"]:
                        self.target["cid"] = self.state["cid"] = cid
                        self.record.save("已从原 Ads 页面核实并绑定客户编号。")
            if reply["state"] == "admin" and reply.get("adminId"):
                self.admin_id = reply["adminId"]
                return
            self._wait(1)
        raise Pause("未能唯一确认当前邮箱、CID 和管理员权限。")

    def _open(self, screen: str) -> None:
        reply = self._send("open", screen)
        if reply["state"] != "opened":
            raise Pause("未能打开指定 Cloud 页面，已保留现场。")
        self._bind(self.job, reply.get("cloudTab"))
        self.job["screen"] = screen
        self.record.save("已绑定目标项目页面。")
        self._wait(1)

    def _read(self, screen: str, expected: set[str]) -> tuple[str, str]:
        if self.job.get("screen") != screen:
            self._open(screen)
        end = self.clock() + PAGE_SECONDS
        previous = None
        while self.clock() < end:
            reply = self._send("read", screen)
            status, document = reply["state"], reply.get("documentId")
            current = (status, document) if status in expected and document else None
            if current and previous == current:
                return current
            previous = current
            self._wait(1)
        if self.job.get("waiting"):
            raise Unconfirmed("尚未回读到原申请或操作的明确结果，禁止重提。")
        raise Pause("页面仍在加载或存在矛盾提示，未认定 API 申请失败。")

    def _click(self, action: str, screen: str, document: str) -> None:
        grant = ACTIONS[action]
        used = self.job.get("used", [])
        if (
            grant not in self.grants
            or action in used
            or self.job.get("waiting")
            or self.job.get("review")
        ):
            raise Unconfirmed("未授权或此前已有申请记录，已阻止重复提交。")
        self._check()
        message = f"已记录「{API_ACTIONS[grant]}」意图，重连时只核对回执。"
        # reserve_api_intent atomically changes the in-memory waiting/used
        # model and the durable checkpoint+ledger. On INSERT/seal failure it
        # restores the pre-registration model before propagating.
        self.record.reserve_api_intent(action, message)
        try:
            self.progress("ads_api", message)
            # This guard runs before the bridge send. Any stop/cancel or
            # reporter/DB exception raised here proves the browser received
            # zero write commands, so the durable intent recorded above can be
            # safely released for the same task.
            self._check()
        except Exception:
            self.record.release_api_intent(
                action,
                f"「{API_ACTIONS[grant]}」尚未派发即已中止，已撤销本次意图，原任务可继续。",
            )
            raise
        # From this point on the request may have reached the browser: any
        # timeout, error, disconnect or ambiguous reply keeps the full guard.
        if self._dispatch(action, screen, document)["state"] != "clicked":
            raise Unconfirmed("操作返回结果不明确，保留原任务并禁止重提。")
        self._wait(2)

    def _service(self, new: bool) -> tuple[TaskStatus, str] | None:
        if new and "create" not in self.job.get("used", []):
            self._progress("正在核对新项目名称、项目 ID 和所属组织。")
            state, doc = self._read("create", {"blank", "ready"})
            if state == "blank":
                if self._send("prepare", "create", doc)["state"] != "prepared":
                    raise Pause("未能核实项目名称，已保留现场。")
                state, doc = self._read("create", {"ready"})
            self._click("create", "create", doc)
        if "enable" not in self.job.get("used", []):
            self._progress("正在核对目标项目及 Google Ads API 启用状态。")
            state, doc = self._read("library", {"disabled", "enabled"})
            if self.job.get("waiting") == "create":
                self.record.confirm_project()
            if state == "disabled":
                if "enable_api" not in self.grants:
                    return OUTCOMES["disabled"]
                self._click("enable", "library", doc)
        self._read("metrics", {"enabled"})
        self.job.pop("waiting", None)
        self.job["enabled"] = True
        self._progress("已从项目指标页确认 API 已启用，正在核对实际访问权限。")
        return None

    def _recheck_service(self) -> bool:
        """A past enable receipt is not evidence of the current service status."""
        self._progress("正在只读复核当前项目的 API 启用状态。")
        state, _ = self._read("library", {"enabled", "disabled"})
        if state == "enabled":
            state, _ = self._read("metrics", {"enabled", "disabled"})
        return state == "enabled"

    def _access(self) -> tuple[TaskStatus, str]:
        decisions = {"approved", "pending", "denied"}
        if self.job.get("review"):
            self._open("overview")
        elif "apply" not in self.job.get("used", []):
            state, doc = self._read("overview", decisions | {"eligible", "test"})
            if state in {"approved", "denied"}:
                return OUTCOMES[state]
            if state == "eligible" and "apply_explorer" in self.grants:
                self._click("apply", "overview", doc)
            elif state != "pending":
                return OUTCOMES["test"]
            else:
                self.job["review"] = True
                return OUTCOMES["pending"]
        for check in range(REVIEW_CHECKS):
            state, _ = self._read("overview", decisions)
            self.job.pop("waiting", None)
            if state != "pending":
                return OUTCOMES[state]
            self.job["review"] = True
            self._progress(f"Explorer 正在审核，仅回读原申请（{check + 1}/{REVIEW_CHECKS}）。")
            if check + 1 < REVIEW_CHECKS:
                self._wait(REVIEW_INTERVAL)
                if not self._recheck_service():
                    return OUTCOMES["disabled"]
                self._open("overview")
        return OUTCOMES["pending"]

    def _await_service_account(self, email: str) -> tuple[TaskStatus, str] | None:
        """Confirm creation from the IAM list; never retry an ambiguous create."""
        self._open("serviceaccounts")
        end = self.clock() + PAGE_SECONDS
        while self.clock() < end:
            reply = self._send("read", "serviceaccounts")
            state, document = reply["state"], reply.get("documentId")
            if state == "created" and document:
                self.job["service_account"] = email
                self.job.pop("waiting", None)
                self._progress("已创建并核对 Cloud 服务账号。")
                return None
            if state not in {"absent", "loading"}:
                raise Pause(ERRORS.get(state, "未能核对新建服务账号，请保留原 Cloud 页面。"))
            self._wait(1)
        raise Unconfirmed("服务账号创建尚无明确回执，请保留原 Cloud 页面核对，禁止重复创建。")

    def _ensure_service_account(self) -> tuple[TaskStatus, str] | None:
        email = self.target["serviceAccount"]
        self._progress("正在核对目标 Cloud 服务账号。")
        state, document = self._read("serviceaccounts", {"absent", "created"})
        if state == "created":
            self.job["service_account"] = email
            self.job.pop("waiting", None)
            return None
        if "create_service_account" not in self.grants:
            raise Pause("目标 Cloud 服务账号尚未创建，请授权创建服务账号或先核对现有服务账号。")
        if "service" in self.job.get("used", []):
            return self._await_service_account(email)
        self._progress("正在核对服务账号名称、ID 与描述。")
        state, document = self._read("serviceaccount", {"blank", "ready"})
        if state == "blank":
            if self._send("prepare", "serviceaccount", document)["state"] != "prepared":
                raise Pause("未能核实服务账号表单，已保留现场。")
            state, document = self._read("serviceaccount", {"ready"})
        self._click("service", "serviceaccount", document)
        return self._await_service_account(email)

    def _ensure_service_account_user(self) -> tuple[TaskStatus, str] | None:
        self._progress("正在核对服务账号是否已加入 Google Ads 账户用户。")
        reply = self._send("users")
        if reply["state"] == "admin" and reply.get("serviceAccountAdded") is True:
            self.job["service_account_user"] = True
            self.job.pop("waiting", None)
            return None
        if reply["state"] == "existing":
            raise Pause(ERRORS["existing"])
        if "add_service_account_user" not in self.grants:
            raise Pause("Cloud 服务账号已创建，但任务未授权将其添加到 Google Ads 账户用户。")
        if "invite" not in self.job.get("used", []):
            self._click("invite", "users", self.admin_id)
        self._progress("正在核对服务账号用户邀请的 Google Ads 回执。")
        end = self.clock() + PAGE_SECONDS
        while self.clock() < end:
            reply = self._send("users")
            state = reply["state"]
            if state == "admin" and reply.get("serviceAccountAdded") is True:
                self.job["service_account_user"] = True
                self.job.pop("waiting", None)
                self._progress("已确认服务账号以 Standard 访问级别加入 Google Ads 账户用户，API 接入配置完成。")
                return None
            if state not in {"admin", "loading", "missing"}:
                raise Pause(ERRORS.get(state, "无法核对服务账号用户回执。"))
            self._wait(1)
        raise Unconfirmed("服务账号用户邀请尚无明确回执，请保留原页面核对，禁止重复邀请。")

    def run(self) -> tuple[TaskStatus, str]:
        params = self.record.task.params
        cid = params["cid"] or self.state.get("cid", "")
        if self.record.task.mode != "api" or not params["email"] or (self.job.get("tab") and not cid):
            raise Pause("API 任务缺少已核实的目标。")
        if self.job.get("shared_project"):
            # Reuse an already configured Cloud project/service account owned by
            # a different Google identity. Only the Ads Users grant is needed
            # here; never open or modify the inaccessible Cloud project.
            project = params["api_project"]
            if self.job.get("project") != project or not project or project == "new":
                raise Pause("共享 Cloud 项目与原任务不一致。")
            if "add_service_account_user" not in self.grants:
                raise Pause("共享 Cloud 项目未授权将其服务账号加入当前 Ads 账户。")
            self.target = {"email": params["email"], "cid": cid, "project": project,
                           "serviceAccount": service_account_email(project)}
            self._progress("正在核对 Ads 账号、客户编号和管理员权限（复用已有 Cloud 项目服务账号）。")
            self._admin()
            follow_up = self._ensure_service_account_user()
            if follow_up:
                return follow_up
            return "api_approved", (
                f"已复用已有 Cloud 项目 {project} 的服务账号 {service_account_email(project)}，"
                "并确认其以 Standard 访问级别加入当前 Google Ads 账户用户。"
            )
        new = params["api_project"] == "new"
        if "project" not in self.job:
            self.job["project"] = "gmc-ads-" + secrets.token_hex(6) if new else params["api_project"]
        if (not new and self.job["project"] != params["api_project"]) or (
            new and "create_project" not in self.grants
        ):
            raise Pause("Cloud 项目与原任务不一致。")
        self.target = {"email": params["email"], "cid": cid, "project": self.job["project"]}
        if self.grants & SERVICE_ACCOUNT_GRANTS:
            self.target["serviceAccount"] = service_account_email(self.job["project"])
        self._progress("正在核对 Ads 账号、客户编号和管理员权限。")
        self._admin()
        if self.job.get("enabled"):
            if not self._recheck_service():
                return OUTCOMES["disabled"]
        else:
            result = self._service(new)
            if result:
                return result
        result = self._access()
        if result[0] != "api_approved" or not (self.grants & SERVICE_ACCOUNT_GRANTS):
            return result
        # Explorer approval ends the review-only phase. The follow-up has its
        # own sealed intents, so release the review read guard here.
        self.job.pop("review", None)
        follow_up = self._ensure_service_account()
        if follow_up:
            return follow_up
        follow_up = self._ensure_service_account_user()
        if follow_up:
            return follow_up
        return "api_approved", "已核实当前项目具备 API 访问权限，服务账号已创建并以 Standard 访问级别添加到 Google Ads 账户用户。"
