"""Stage-driven execution shared by approved releases and the local Automa editor."""

import json
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any

from contracts.ads_catalog import ADS_CONTROLS, EDITABLE_SCHEMA

from .ads_inputs import ACTIONS
from .ads_state import Checkpoint
from .storage import ClientError
from .workflows.transport import Unconfirmed

MANUAL_WAIT_SECONDS = 15 * 60
MANUAL_POLL_SECONDS = 3
PAGE_WAIT_SECONDS = 45
SIGNUP_ENTRY_WAIT_SECONDS = 10
INTRO_RECOVERY_WAIT_SECONDS = 20
# Independent cumulative deadline for an already pending write receipt. Page
# reloads, document changes and progress resets never extend this deadline.
RECEIPT_WAIT_SECONDS = 45
WORKSPACE_WAIT_SECONDS = 45
# Only explicit business steps after the terms gate can clear manual_terms.
# Returning to earlier/account pages never counts as the owner's confirmation.
TERMS_CONFIRMED_STAGES = frozenset(
    {
        "billing",
        "created",
        "tag",
        "verification",
        "identity",
        "reviewing",
        "verified",
        "rejected",
        "supplement",
        "pay",
        "receipt",
    }
)
PROGRESS_TRANSPORT_KEYS = frozenset(
    {"documentId", "paymentDocument", "identityDocument", "onPolicy", "identity", "language"}
)

STAGES = {
    "ads-target": {"workspace", "landing", "intro", "accounts"},
    "ads-business": {"business", "review", "link", "goal", "leave"},
    "ads-settings": {"settings"},
    "ads-billing": {"payment", "terms", "billing", "disclosure", "created"},
    "ads-verification": {"tag", "verification", "identity", "pay", "receipt"},
    "ads-review": {"reviewing", "verified", "rejected", "supplement"},
}
STAGE_LABEL = {stage: label for label, stages in STAGES.items() for stage in stages}
STAGE_ORDER = {label: index for index, label in enumerate(STAGES)}
LABELS = {
    "ads-target": "核对目标账号",
    "ads-business": "核对业务资料和仅开户选项",
    "ads-settings": "核对美国、洛杉矶时区与美元",
    "ads-billing": "核对账单与开户状态",
    "ads-verification": "核对广告客户验证任务",
    "ads-review": "查询审核状态",
}
OUTCOMES = {
    "verified": "Google 已确认验证通过。",
    "rejected": "Google 显示验证未通过，请查看原账号。",
    "supplement": "Google 要求补充资料，请核对原账号。",
    "reviewing": "仍在审核中，已保留环境，可稍后继续查询。",
}
ERRORS = {
    "identity-missing": "页面未提供足够的账号信息，请核对登录身份及目标 CID。",
    "identity-mismatch": "当前账号与任务目标不符，已暂停。",
    "identity-ambiguous": "发现多个候选账号，请在原浏览器选定目标 Ads 账号后继续。",
    "signup-entry-timeout": "等待 Ads 切换到填写商家资料的页面超时，已保留原标签页。",
    "signup-entry-unexpected": "首次开户未进入商家资料页面，已暂停，请核对原标签页。",
    "recovery-context": "这条记录不符合原任务恢复条件，请核对执行记录。",
    "recovery-page-missing": "浏览器未恢复商家资料页。请在此环境的历史记录中打开原 Ads 商家资料页，再点「恢复原任务」。",
    "recovery-page-changed": "只读核对期间页面发生变化，已保留原任务，请核对商家资料页后重试。",
    "sign-in": "请在原环境完成登录或安全验证后继续。",
    "gmail-entry": "未能确认指定邮箱的 Google 应用菜单或 Ads 入口。",
    "language-authorization": "需要切换为英文，当前任务尚未授权修改设置。",
    "language-unconfirmed": "无法核对英文界面设置，请检查原账号。",
    "missing-tab": "工作流标签页已关闭，请检查原环境。",
    "ambiguous-tab": "检测到多个 Ads 标签页，请核对本次任务。",
    "payment-frame": "付款控件位于独立框架，请在原页面完成操作后继续核对。",
    "amount-unconfirmed": "无法唯一确认应付金额与币种，已暂停。",
    "receipt-unconfirmed": "付款回执的金额、币种或交易与本次付款不符，请保留原页面核对，禁止重付。",
    "document-invalid": "证件图片不可用，请核对格式和大小。",
    "document-rejected": "当前证件未通过页面校验，请核对原提交，不能自动重传。",
    "document-type": "请在验证资料中选定与页面相符的证件类型。",
    "document-control": "无法唯一确认本次证件上传控件，已暂停。",
    "document-unconfirmed": "当前页面已存在其他文件，已阻止覆盖。",
    "amount-changed": "付款金额已变化，已暂停。",
    "verification-manual": "验证页面缺少可唯一识别的任务，请核对待办。",
    "verification-ambiguous": "检测到多个验证任务或无法确认侧栏归属，请在原标签页核对。",
    "verification-unknown": "无法识别验证待办类型，请在原页面核对任务名称。",
    "control-disabled": "验证按钮尚不可用，请检查页面提示后再继续。",
    "parent-not-ready": "验证主页面尚未就绪，请检查当前标签页和扩展加载状态。",
    "unrecognized-origin": "已离开可识别的 Ads 页面，请核对原标签页。",
    "ambiguous-dialog": "页面存在多个弹窗，请核对当前验证窗口。",
    "unsupported-page": "当前地址不属于支持的开户或验证步骤，请核对原标签页。",
    "page-unavailable": "扩展未能读取当前页面，请核对原标签页和扩展版本。",
    "page-changed": "页面已切换，等待核对上次操作。",
    "manual": "请在原环境完成页面要求的人工操作。",
    "terms-manual": "本次未授权同意条款，请在原页面确认或补充本次授权后继续。",
    "payment-manual": "本次未授权一次性付款。请核对原页面，保留付款回执或补充精确金额授权后继续。",
    "field-required": "本步缺少必填资料，请在原页面核对。",
    "answer-required": "本步缺少与实际情况对应的选择，已暂停。",
    "signup-security": "页面要求安全验证，请本人在原浏览器完成后继续。",
    "signup-payment-declined": "Google 明确拒绝了付款方式，已停止自动操作，请核对原页面。",
    "signup-card-check": "付款方式需要本人核验，已停止操作，请在原窗口处理。",
    "signup-login-protection": "登录遇到账号保护提示，请本人检查账号状态后再继续。",
    "signup-blocker": "页面提示存在浏览器或扩展拦截，请检查原环境后再继续。",
    "signup-form-error": "开户表单有错误提示，请在原页面核对资料，系统不会重复提交。",
    "signup-link-ambiguous": "关联页面的操作不唯一，已停止，请核对原窗口。",
    "signup-review-incomplete": "业务资料核对页尚未就绪或内容不完整，请核对原页面。",
    "signup-choice-ambiguous": "开户页面存在多个候选选项，请核对后继续。",
    "stage-changed": "执行前页面步骤已发生变化，请核对原任务，系统不会重复点击。",
}
# Only fixed labels go into the encrypted checkpoint. Form values, URLs and
# visible page text are not navigation identities.
NAVIGATION_STAGES = {"intro", "link", "goal", "leave", "created", "tag", "receipt", "verification"}
NAVIGATION_KEYS = {"link": {"products", "linked", "more"}, "tag": {"later", "confirm", "warning"}}
KNOWN_STAGES = frozenset().union(*STAGES.values())
TRANSIENT_READ_ERRORS = frozenset(
    {
        "identity-missing",
        "ambiguous-dialog",
        "page-unavailable",
        "parent-not-ready",
        "verification-unknown",
        "control-disabled",
    }
)
# A page may request one grant, never invent a new action key for a spent grant.
ACTIONS_BY_ID = {
    "settings": "settings",
    "terms": "terms",
    "payment.card": "save_payment",
    "billing.profile": "submit_billing",
    "billing.submit": "submit_billing",
    "disclosure.submit": "submit_billing",
    "pay": "pay",
    **{
        "identity." + part: "submit_identity"
        for part in (
            "start",
            "front",
            "upload_front",
            "back",
            "upload_back",
            "document",
            "eu",
            "organization",
            "payer",
            "address",
            "address_confirm",
            "ssn",
        )
    },
}
ACTION_STAGES = {
    "settings": "settings",
    "terms": "terms",
    "pay": "pay",
    "submit_billing": "billing",
    "save_payment": "payment",
    "submit_identity": "identity",
}
READBACKS = {
    "settings": {"billing", "payment", "terms", "created"},
    "terms": {"billing", "payment", "created"},
    "billing.submit": {"created", "tag", "verification"},
    "disclosure.submit": {"created", "tag", "verification", "identity", "reviewing", "verified", "rejected", "supplement"},
}
OBSERVATIONS = {
    "account": {"existing", "created", "signup"},
    "billing": {"saved", "required"},
    "verification": {"reviewing", "verified", "rejected", "supplement", "required"},
}


GRAPH_COMPLETE = "completed", "已完成画布中的节点。"


class Pause(ClientError):
    pass


def waiting_for_signup(reply: dict, mode: str) -> bool:
    return (
        mode == "create"
        and reply.get("stage") == "accounts"
        and reply.get("error") in (None, "identity-ambiguous")
    )


def _email_key(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    email = value.strip().lower()
    name, _, domain = email.partition("@")
    if name and domain in {"gmail.com", "googlemail.com"}:
        return name.replace(".", "") + "@gmail.com"
    return email


def _page_progress(page: dict[str, Any]) -> str:
    """Fingerprint observable business state, excluding transport-only fields."""
    return json.dumps(
        {key: value for key, value in page.items() if key not in PROGRESS_TRANSPORT_KEYS},
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )


def _navigation(page: dict[str, Any]) -> str | None:
    """Distinguish a one-shot navigation from multiple field edits on the same page."""
    stage = page["stage"]
    if stage not in NAVIGATION_STAGES and not (
        stage in {"business", "review"} and page.get("navigation") is True
    ):
        return None
    key = page.get("navigationKey")
    if key is not None:
        if not isinstance(key, str) or key not in NAVIGATION_KEYS.get(stage, set()):
            raise Pause("无法识别当前导航子步骤，请在原页面核对。")
        return f"nav:{stage}:{key}"
    return f"nav:{stage}"


class Flow:
    def __init__(
        self,
        record: Checkpoint,
        bridge,
        progress: Callable,
        stop: Callable[[], bool],
        *,
        on_confirm: Callable[[str], None] = lambda action: None,
        clock=time.time,
        sleep=time.sleep,
    ):
        self.record = record
        self.state = record.state
        self.bridge = bridge
        self.progress = progress
        self.stop = stop
        self.on_confirm = on_confirm
        self.clock = clock
        self.sleep = sleep
        self.nodes = {n["label"]: n for n in record.graph["nodes"]}
        self.steps = (
            record.graph["nodes"][1:] if record.graph.get("schemaVersion") == EDITABLE_SCHEMA else None
        )
        self.interval = self.nodes.get("ads-review", {}).get("data", {}).get("intervalSeconds", 15)
        if self.steps is not None:
            order = [STAGE_ORDER[node["label"]] for node in self.steps if node["label"] in STAGE_ORDER]
            self.default_order = order == sorted(order)
        self.visited_policy = False
        self.selected_account: str | None = None
        self.review_only = bool(self.state.get("review_until"))
        self.resume_check = bool(self.mode == "check" and self.state.get("tab"))
        self.refreshing_document = None
        self.bound = False
        self._receipt_action = None
        self._receipt_deadline = 0.0
        self.last_stage = self.last_node = ""

    @property
    def mode(self):
        if self.review_only:
            return "check"
        return self.record.task.mode

    def _wait(self, seconds: float):
        end = self.clock() + max(seconds, 0)
        while self.clock() < end:
            if self.stop():
                raise Pause("已暂停，等待从原任务继续。")
            self.sleep(max(0, min(end - self.clock(), 0.5)))

    def _report(self, stage: str, message: str = "", *, node=None):
        label = STAGE_LABEL.get(stage, "ads-target")
        node = node or self.nodes.get(label)
        self.record.stage = label.replace("-", "_")
        if node:
            self.record.snapshot["node"] = node["id"]
        else:
            self.record.snapshot.pop("node", None)
        text = message or LABELS[label]
        self.record.save(text)
        self.progress(self.record.stage, text)

    def _params(self, stage="", page=None):
        params = self.record.task.params
        result = {"email": params["email"], "cid": self.state.get("cid") or params["cid"]}
        if self.mode == "check":
            return result
        if stage == "business" and params.get("website_url"):
            result["website_url"] = params["website_url"]
        if stage == "settings":
            result.update({k: params[k] for k in ("country", "timezone", "currency")})
        if stage in ("payment", "billing"):
            card_fields = {"card_number", "expiry", "cvv"}
            result["billing"] = {
                key: value
                for key, value in params.get("billing", {}).items()
                if key == "name" or (key in card_fields) == (stage == "payment")
            }
        if stage == "identity":
            if "submit_identity" not in self.record.task.authorization["actions"]:
                raise Pause("本次任务未授权提交验证资料，请核对后继续。")
            if page and page.get("identityStep") == "start":
                return result
            data = params.get("identity", {})
            scope = (page or {}).get("identityScope", "questions")
            allowed = {
                "questions": {"eu_political", "manages_others", "payer_self", "full_name"},
                "personal": {"full_name", "street", "city", "state", "zip", "dob", "ssn"},
                "document": {"document_type", "front", "back", "full_name", "dob"},
            }
            if scope not in allowed or (scope != "questions" and not result["cid"]):
                raise Pause("无法核对验证表单类型或客户编号，未发送个人资料。")
            keys = allowed[scope]
            if page and "identityFields" in page:
                fields = page["identityFields"]
                if not isinstance(fields, list) or not all(
                    isinstance(k, str) and k in keys for k in fields
                ):
                    raise Pause("无法确认本次验证字段，未发送个人资料。")
                keys = keys.intersection(fields)
            result["identity"] = {key: value for key, value in data.items() if key in keys}
        return result

    def _instructions(self, node):
        if not node:
            return {}
        if node["label"] == "ads-action":
            data = node["data"]
            result = {"operation": data}
            if data["control"] == "business.next":
                label = next(
                    (
                        previous["data"]["label"]
                        for previous in reversed(self.steps[: self._graph_position()])
                        if previous["label"] == "ads-action"
                        and previous["data"]["control"] == "business.website"
                    ),
                    "",
                )
                if label:
                    result["selectors"] = {"business.website": label}
            return result
        return {"selectors": node["data"]["actions"]} if node["data"].get("actions") else {}

    def _identity_options(self, page=None):
        if self.mode == "check" or self.state.get("awaiting_person"):
            return {}
        if "submit_identity" not in self.record.task.authorization["actions"]:
            return {}
        opts = {"allowIdentity": True}
        if page and page.get("identityStep"):
            opts["identityStep"] = page["identityStep"]
        if page and page.get("identityScope"):
            opts["identityScope"] = page["identityScope"]
            if page.get("identityFields"):
                opts["identityFields"] = page["identityFields"]
        return opts

    def _read(self, stage="", *, node=None, probe=False, page=None, allow_login=True):
        watching = self.state.get("awaiting_person")
        binding = {}
        if page is not None:
            if not page.get("documentId"):
                raise Unconfirmed("无法绑定当前步骤的页面。")
            binding = {
                k: page[k] for k in ("documentId", "paymentDocument", "identityDocument") if page.get(k)
            }
        return self.bridge.send(
            "page",
            **binding,
            **({"allow_login": False} if not allow_login else {}),
            request={
                "action": "read",
                "mode": "check" if watching else self.mode,
                "params": self._params("" if watching else stage, page),
                **self._identity_options(page),
                **({"probeOnly": True} if probe else self._instructions(node)),
            },
        )

    def _await_person(self, page: dict[str, Any]) -> dict[str, Any]:
        """Observe the same Ads tab only. A disappearing dialog isn't a verification result."""
        until = self.clock() + MANUAL_WAIT_SECONDS
        candidate: tuple[str, str] | None = None
        previous = ""
        next_update = 0.0
        if not self.state.get("awaiting_person"):
            self.state["awaiting_person"] = True
            self.record.snapshot["waiting_for_user"] = True
            # Persist the original tab before a stop request can interrupt the first poll.
            self._report("verification", "已保留原验证标签页，开始只读回查。")
        self.resume_check = False
        while not self.stop():
            if self.clock() >= until:
                raise Pause("等待本人验证超时，已保留原任务。请在原标签页核对后继续。")
            stage, error = page.get("stage"), page.get("error")
            if error and error not in TRANSIENT_READ_ERRORS:
                raise Pause(ERRORS.get(error, "验证页状态异常，请在原标签页核对。"))
            if stage in {"accounts", "workspace", "landing"}:
                raise Pause("已离开原验证页面，已停止自动回读。请在原标签页核对账号。")
            current = None
            if not error and stage not in {"loading", "unknown"}:
                # Don't expose the first, potentially transient, success in task history.
                self._verify({"identity": page.get("identity")})
                if not self.state.get("cid"):
                    raise Pause(ERRORS["identity-missing"])
                if (
                    not page.get("manualVerification")
                    and not page.get("manualFrame")
                    and page.get("onPolicy")
                    and page.get("documentId")
                    and stage in OUTCOMES
                    and page.get("verification") == stage
                    and not any(page.get(key) for key in ("required", "actionId", "needs"))
                ):
                    current = (stage, page["documentId"])
            if current and candidate == current:
                if not self._acknowledge(page):
                    raise Unconfirmed("验证结果无法证明上一步提交成功，已保留原任务，请核对。")
                self.state.pop("awaiting_person")
                self.record.snapshot.pop("waiting_for_user", None)
                self._report("verification", "已连续两次核对原账号的验证结果，继续处理审核状态。")
                return page
            candidate = current
            if current:
                message = "已读到验证结果，正在复核原账号和页面状态。"
            elif page.get("manualFrame"):
                message = "等待本人在原标签页的验证侧栏完成操作。请保留页面，完成后自动回读。"
            elif page.get("manualVerification"):
                message = "请本人在原标签页完成验证。系统只读等待，无需反复点击继续。"
            elif error:
                message = ERRORS[error]
            elif stage in {"verification", "identity"}:
                message = "已回到原账号的验证页，尚未读到明确的审核结果。请检查是否仍有待办。"
            else:
                message = "尚未读到明确的验证结果。请保持原验证页打开，系统将自动复查。"
            self.record.snapshot["waiting_for_user"] = True
            if previous != message:
                self._report("verification", message)
                previous = message
                next_update = self.clock() + 30
            elif self.clock() >= next_update:
                self.progress("ads_verification", f"{message} 剩余等待 {int(until - self.clock())} 秒。")
                next_update = self.clock() + 30
            self._wait(min(MANUAL_POLL_SECONDS, until - self.clock()))
            page = self._read()
        raise Pause("人工验证回读已暂停，保留原任务和标签页。")

    def _verify(self, page: dict[str, Any], *, observe: bool = True) -> None:
        stage = page.get("stage")
        if stage in OUTCOMES and (
            page.get("verification") not in (None, stage)
            or any(
                page.get(k)
                for k in ("required", "actionId", "needs", "manualFrame", "manualVerification")
            )
        ):
            raise Pause("验证状态与页面待办不一致，请核对原任务。")
        if stage == "landing" and self.mode == "create":
            return
        observed = page.get("identity") or {}
        target = self._params()
        if not any(target.values()):
            raise Pause(ERRORS["identity-missing"])
        for key, value in target.items():
            actual = observed.get(key)
            if key == "email":
                value, actual = _email_key(value), _email_key(actual)
            if value and value != actual:
                raise Pause(ERRORS["identity-mismatch"])
        cid = observed.get("cid", "")
        if cid and (len(cid) != 10 or not cid.isascii() or not cid.isdigit()):
            raise Pause(ERRORS["identity-mismatch"])
        if cid and not self.state.get("cid"):
            self.state["cid"] = cid
            self.record.save("已绑定目标客户编号。")
        self.bound = True
        if not observe:
            return
        for field, allowed in OBSERVATIONS.items():
            if page.get(field) in allowed:
                if field == "account" and self.record.snapshot.get(field) == "created":
                    continue
                self.record.snapshot[field] = page[field]

    def _permit(self, page: dict) -> dict:
        grant, action = page.get("required"), page.get("actionId")
        if not grant:
            return {}
        if (
            not self.bound
            or ACTIONS_BY_ID.get(action) != grant
            or (
                ACTION_STAGES.get(grant) != page["stage"]
                and not (grant == "submit_billing" and page["stage"] == "disclosure")
            )
        ):
            raise Pause("当前控件无法匹配到预授权动作。")
        auth = self.record.task.authorization
        if grant not in auth["actions"]:
            raise Pause(f"本次任务未授权「{ACTIONS[grant]}」，请核对后继续。")
        if action in self.state.get("used", []):
            raise Unconfirmed("本次任务已执行过该动作，请核对原回执。")
        permission = {"permit": grant, "actionId": action}
        if grant == "pay":
            if (
                not self.state.get("cid")
                or page.get("amount") != auth.get("amount")
                or page.get("currency") != "USD"
            ):
                raise Pause("应付金额或币种与本次授权不匹配，或缺少客户编号。")
            permission.update(amount=auth["amount"], currency=auth["currency"])
            if page.get("paymentReference"):
                permission["paymentReference"] = page["paymentReference"]
        if page.get("acceptsTerms") and "terms" not in auth["actions"]:
            raise Pause("本次任务未授权接受条款。")
        if page.get("acceptsTerms"):
            permission["termsAllowed"] = True
        return permission

    def _check_receipt(self, page: dict[str, Any]) -> None:
        expected = self.state.get("payment_expected") or self.record.task.authorization
        if not (
            self.state.get("cid")
            and expected.get("amount")
            and page.get("amount") == expected["amount"]
            and page.get("currency") == expected.get("currency") == "USD"
            and (
                not expected.get("paymentReference")
                or page.get("paymentReference") == expected["paymentReference"]
            )
        ):
            raise Unconfirmed(ERRORS["receipt-unconfirmed"])

    def _acknowledge(self, page: dict[str, Any]) -> bool:
        """Only a positive readback can clear a persisted submission intent."""
        action = self.state.get("pending")
        if not action:
            return True
        stage = page["stage"]
        if action.startswith("nav:"):
            _, source, *key = action.split(":")
            if stage not in KNOWN_STAGES or stage in {"landing", "accounts"}:
                return False
            if stage == source:
                # The products/linked and tag/confirmation screens can share a
                # document and a stage. Neither a reload nor a spinner proves progress.
                if not key or not page.get("navigationKey") or _navigation(page) == action:
                    return False
            if source != "verification":
                self.state.setdefault("completed_navigation", []).append(action)
            if source == "intro":
                self.state.pop("intro_route", None)
            acknowledged = True
        elif action == "payment.card":
            acknowledged = page.get("billing") == "saved" or stage == "created"
        elif action == "pay":
            acknowledged = stage == "receipt"
            if acknowledged:
                self._check_receipt(page)
        elif action in READBACKS:
            acknowledged = stage in READBACKS[action]
            if action == "terms" and stage == "billing":
                acknowledged = page.get("termsAccepted") is True
        elif action == "billing.profile":
            acknowledged = stage in {"payment", "terms", "created"} or (
                stage == "billing"
                and not page.get("error")
                and (page.get("actionId") == "billing.submit" or page.get("profileCreated") is True)
            )
        elif action in ACTIONS_BY_ID and action.startswith("identity."):
            acknowledged = stage in {"verification", "verified", "reviewing", "rejected", "supplement"}
            # A recognized one-off payment can follow a submitted identity form
            # directly. Uploading one side alone is not a completed form.
            if stage == "pay" and action not in {"identity.front", "identity.back"}:
                acknowledged = (
                    page.get("onPolicy") is True
                    and page.get("actionId") == "pay"
                    and page.get("required") == "pay"
                    and bool(page.get("amount"))
                    and page.get("currency") == "USD"
                )
            # Several verification forms share one URL and the same top-level
            # stage. Only advance when a distinct known subtask is present.
            next_id = page.get("actionId")
            if stage == "identity" and page.get("identityStep") in {
                "address",
                "ssn",
                "document",
                "eu",
                "organization",
                "payer",
            }:
                next_step = "identity." + page["identityStep"]
                acknowledged = (
                    action not in {"identity.front", "identity.back"}
                    and next_step != action
                    and next_step not in self.state.get("used", [])
                )
            if stage == "identity" and page.get("required") == "submit_identity":
                acknowledged = (
                    ACTIONS_BY_ID.get(next_id) == "submit_identity"
                    and next_id != action
                    and next_id not in self.state.get("used", [])
                )
        else:
            return False
        if not acknowledged:
            return False
        self.state.pop("pending")
        self.record.save("已核对上一步的页面结果。")
        self.on_confirm(action)
        return True

    def _advance(self, page: dict[str, Any], *, node=None) -> bool:
        stage = page["stage"]
        if self.stop():
            raise Pause("已暂停，等待从原任务继续。")
        if self.mode == "check":
            raise Pause("状态查询已停止，未执行写入。")
        auth = self._permit(page)
        explicit = node and node["label"] == "ads-action"
        if explicit:
            if auth:
                raise Pause("该画布操作无法使用任务预授权。")
            self.state["graph_pending"] = node["id"]
            self.record.save("已登记画布操作，等待页面确认。")
        elif auth:
            if auth["permit"] == "pay":
                self.state["payment_expected"] = {
                    k: auth[k] for k in ("amount", "currency", "paymentReference") if k in auth
                }
            self.state["pending"] = auth["actionId"]
            self.state.setdefault("used", []).append(auth["actionId"])
            self.record.save("正在核对提交结果。")
        elif navigation := _navigation(page):
            if navigation in self.state.get("completed_navigation", []):
                raise Pause("页面已退回完成过的步骤，请核对原窗口，系统不会重复点击。")
            self.state["pending"] = navigation
            # Only the bridge's restricted numeric Ads routing fields are
            # retained in encrypted state. Never log a navigation URL.
            if navigation == "nav:intro" and page.get("businessRoute") and self.mode == "create":
                self.state["intro_route"] = page["businessRoute"]
            self.record.save("已记录导航步骤，等待原标签页切换。")
            if page.get("navigationKey"):
                auth["expectedNavigationKey"] = page["navigationKey"]
            if page.get("navigation"):
                auth["expectedNavigation"] = True
        if stage == "receipt" and self.state.get("payment_expected"):
            self._check_receipt(page)
            auth["receipt"] = {
                key: page[key] for key in ("amount", "currency", "paymentReference") if key in page
            }
        result = self.bridge.send(
            "page",
            documentId=page["documentId"],
            paymentDocument=page.get("paymentDocument"),
            identityDocument=page.get("identityDocument"),
            request={
                "action": "advance",
                "expectedStage": stage,
                "mode": self.mode,
                "params": self._params(stage, page),
                **self._identity_options(page),
                **self._instructions(node),
                **auth,
            },
        )
        if result.get("error") or result.get("changed") is not True:
            if explicit:
                raise Unconfirmed("画布操作尚无明确结果，已阻止重复执行。")
            if result.get("error") == "page-changed":
                # A navigation can destroy the listener before its reply arrives.
                # That is not proof of observable progress; the next read must
                # show a new stage/document before the retry budget resets.
                return False
            raise Pause(ERRORS.get(result.get("error"), "页面控件或授权已变化，请核对当前步骤。"))
        return True

    def _graph_position(self):
        cursor = self.state.get("graph_cursor", 0)
        if type(cursor) is not int or not 0 <= cursor <= len(self.steps):
            raise Unconfirmed("无法核对工作流节点进度。")
        return cursor

    @staticmethod
    def _matches(node, stage):
        if node["label"] == "ads-action":
            return ADS_CONTROLS[node["data"]["control"]]["stage"] == stage
        return stage in STAGES[node["label"]]

    def _select_node(self, stage):
        position = self._graph_position()
        if position == len(self.steps):
            return None
        node = self.steps[position]
        if self._matches(node, stage):
            return node
        current_order = STAGE_ORDER.get(STAGE_LABEL.get(stage), -1)
        if self.state.get("graph_entered"):
            position += 1
            if position == len(self.steps) and current_order > STAGE_ORDER[node["label"]]:
                self._complete_node(position)
                return None
        # Google can legitimately omit an earlier default section, for example
        # when resuming from policy. An explicit control or reordered section
        # must never be skipped based only on the currently visible page.
        for index in range(position, len(self.steps)):
            node = self.steps[index]
            if self._matches(node, stage):
                self._complete_node(index)
                return node
            order = STAGE_ORDER.get(node["label"])
            if (
                not self.default_order
                or order is None
                or order >= current_order
                or node["data"].get("actions")
            ):
                break
        raise Pause("当前页面与画布的执行顺序不匹配，请核对节点和原页面。")

    def _complete_node(self, position):
        self.state["graph_cursor"] = position
        self.state.pop("graph_entered", None)
        self.state.pop("graph_pending", None)
        self.record.save("已确认画布节点进度。")
        return position == len(self.steps)

    def _review(self, page):
        now = self.clock()
        self.record.snapshot["checked_at"] = datetime.fromtimestamp(now, UTC).isoformat()
        if self.mode == "check" and not self.review_only:
            return "reviewing", OUTCOMES["reviewing"]
        if not self.review_only:
            self.state["review_until"] = now + 300
            self.review_only = True
            self._minimize()
        remaining = self.state["review_until"] - now
        if remaining <= 0:
            return "reviewing", OUTCOMES["reviewing"]
        self._report("reviewing", f"已提交，等待审核。剩余约 {int(remaining)} 秒。")
        self._wait(min(self.interval, remaining))
        if self.clock() >= self.state["review_until"]:
            return "reviewing", OUTCOMES["reviewing"]
        self._refresh(page)
        return None

    def _refresh(self, page):
        result = self.bridge.send("refresh", documentId=page["documentId"], target=self._params())
        if result.get("error"):
            raise Unconfirmed("审核页已切换，请核实最新状态。")
        if result.get("reload"):
            self.refreshing_document = page["documentId"]
        self._wait(0.5)

    def _minimize(self):
        if self.record.task.mode in {"create", "resume"}:
            self.state["review_origin"] = self.record.task.mode
            if website := self.record.task.params.get("website_url"):
                self.state["review_website"] = sha256(website.encode()).hexdigest()
        self.record.task = replace(
            self.record.task, params=self._params(), mode="check", authorization={"actions": []}
        )

    def _check_result(self, page):
        stage = page["stage"]
        self.record.snapshot["checked_at"] = datetime.fromtimestamp(self.clock(), UTC).isoformat()
        if stage in OUTCOMES:
            if stage == "reviewing":
                self._minimize()
            return stage, OUTCOMES[stage]
        if stage in {"verification", "identity"}:
            return "completed", "已核对账号，广告客户验证仍有待办。"
        if page.get("account") == "signup" or stage in {"terms", "payment", "billing"}:
            return "completed", "当前账号尚在开户流程中。"
        return "unknown", "当前页面无法确认验证状态，请核对现场。"

    def run(self):
        if self.stop():
            raise Pause("已按照停止请求暂停执行。")
        if (
            self.steps is not None
            and self._graph_position() == len(self.steps)
            and not (self.state.get("graph_pending") or self.state.get("pending"))
        ):
            return GRAPH_COMPLETE
        params = self._params()
        pending = self.record.requires_tab
        tab = self.state.get("tab")
        if pending and (type(tab) is not int or tab <= 0):
            raise Unconfirmed("上次操作缺少原标签页，请保留现场核对。")
        if self.state.get("awaiting_person"):
            self._report("verification", "正在核对原验证标签页，恢复只读回查。")
        else:
            self._report("workspace")
        opened = self.bridge.send(
            "start",
            mode=self.mode,
            email=params["email"],
            tab=tab,
            loginTab=self.state.get("login_tab"),
            requireExisting=pending,
            allowSettings="settings" in self.record.task.authorization["actions"],
        )
        if pending and (opened.get("error") or opened.get("tab") != tab):
            raise Unconfirmed("无法确认原标签页，已阻止重复提交。")
        if opened.get("error"):
            login_tab = opened.get("loginTab")
            if (
                self.mode == "create"
                and opened["error"] == "sign-in"
                and type(login_tab) is int
                and login_tab > 0
            ):
                self.state["login_tab"] = login_tab
            raise Pause(ERRORS.get(opened["error"], "打开 Ads 失败，请核对环境。"))
        if opened.get("tab"):
            self.state.pop("login_tab", None)
            self.state.pop("resume_identity", None)
            self.state["tab"] = opened["tab"]
            self.record.save("已绑定 Ads 页面。")
        return self._loop()

    def _verify_recovery_page(self, page, document_id, target):
        error = page.get("error")
        if error in ("identity-missing", "identity-mismatch", "identity-ambiguous"):
            raise Unconfirmed(ERRORS[error])
        if (
            error
            or page.get("documentId") != document_id
            or page.get("stage") != "business"
            or page.get("account") != "signup"
            or any(
                page.get(key)
                for key in (
                    "onPolicy",
                    "manualFrame",
                    "manualVerification",
                    "required",
                    "actionId",
                    "verification",
                    "billing",
                    "termsAccepted",
                )
            )
        ):
            raise Unconfirmed(ERRORS["recovery-page-changed"])
        identity = page.get("identity")
        if not isinstance(identity, dict) or any(
            identity.get(key) != value for key, value in target.items()
        ):
            raise Unconfirmed(ERRORS["identity-mismatch"])

    def recover_intro(self, marker: str):
        if not self.record.can_recover_intro or self.state.get("intro_recovery_marker") != marker:
            raise Unconfirmed(ERRORS["recovery-context"])
        self._report("workspace", "正在只读核对同一环境的 Ads 账号和商家资料页…")
        target = self._params()
        deadline = self.clock() + INTRO_RECOVERY_WAIT_SECONDS
        restore_after = self.clock() + 3
        allow_restore = bool(self.state.get("intro_route"))
        error = "recovery-page-missing"
        login_completed = False
        while not self.stop() and self.clock() < deadline:
            options = {}
            if allow_restore and error == "recovery-page-missing" and self.clock() >= restore_after:
                options["restore"] = self.state["intro_route"]
                allow_restore = False
            proof = self.bridge.send("recover-intro", target=target, **options)
            if proof.get("recoveryLoginComplete") is True:
                if login_completed:
                    raise Unconfirmed(ERRORS["sign-in"])
                login_completed = True
                allow_restore = False
                deadline = self.clock() + INTRO_RECOVERY_WAIT_SECONDS
                self.progress(self.record.stage, "已返回 Ads，正在重新核对原客户编号和商家资料页…")
                continue
            if proof.get("ok") is True:
                break
            error = proof.get("error", "recovery-context")
            if error not in ("recovery-page-missing", "page-unavailable", "identity-missing"):
                raise Unconfirmed(ERRORS.get(error, ERRORS["recovery-page-changed"]))
            self._wait(min(0.5, deadline - self.clock()))
        else:
            if self.stop():
                raise Pause("已暂停，原任务仍待只读核对。")
            raise Unconfirmed(ERRORS[error])
        tab, document_id = proof.get("tab"), proof.get("documentId")
        if type(tab) is not int or tab <= 0 or not isinstance(document_id, str) or not document_id:
            raise Unconfirmed(ERRORS["recovery-page-changed"])
        if self.stop():
            raise Pause("已暂停，原任务仍待只读核对。")
        if self.clock() >= deadline:
            raise Unconfirmed(ERRORS["recovery-page-missing"])
        verified = self.bridge.send(
            "page",
            documentId=document_id,
            allow_login=False,
            request={"action": "read", "mode": "check", "probeOnly": True, "params": target},
        )
        self._verify_recovery_page(verified, document_id, target)
        if self.stop():
            raise Pause("已暂停，原任务仍待只读核对。")
        # Adopt the already verified tab; requireExisting forbids an entry or
        # login fallback. The business plan must still belong to its document.
        started = self.bridge.send(
            "start",
            mode=self.mode,
            email=target["email"],
            tab=tab,
            requireExisting=True,
            allow_login=False,
        )
        if started.get("error") or started.get("tab") != tab:
            raise Unconfirmed(ERRORS["recovery-page-changed"])
        if self.stop():
            raise Pause("已暂停，原任务仍待只读核对。")
        page = self._read(
            probe=self.steps is not None,
            page={"documentId": document_id},
            allow_login=False,
        )
        self._verify_recovery_page(page, document_id, target)
        if self.stop():
            raise Pause("已暂停，原任务仍待只读核对。")
        self._verify(page, observe=False)
        self.state.update(marker=marker, tab=tab)
        self.state.pop("intro_recovery_marker")
        self.state.pop("login_tab", None)
        if not self._acknowledge(page):
            raise Unconfirmed(ERRORS["recovery-page-changed"])
        self.progress(self.record.stage, "已核对原账号和商家资料页，正在从原任务接续。")
        return self._loop(first_page=page)

    def _open_policy(self, page):
        if self.mode == "create" and not self.state.get("created"):
            raise Pause("已进入现有 Ads 工作区，首次开户任务已暂停。请核对账号或选择接续。")
        language = page.get("language", "").lower()
        change = self.mode != "check" and bool(language) and not language.startswith("en")
        if change and "settings" not in self.record.task.authorization["actions"]:
            raise Pause(ERRORS["language-authorization"])
        reply = self.bridge.send(
            "policy", documentId=page["documentId"], ensureEnglish=change, target=self._params()
        )
        if reply.get("error"):
            raise Pause(ERRORS.get(reply["error"], ERRORS["page-changed"]))
        self.visited_policy = True
        self.resume_check = False

    def _guard_authorization(self, page):
        """Only act on this task's grants. A previous manual handoff stays on the same tab."""
        stage = page["stage"]
        grants = self.record.task.authorization["actions"]
        if self.state.get("manual_terms"):
            self.state.pop("manual_terms")
            self.record.save("已核对条款步骤。")
        if self.state.get("manual_payment"):
            if stage == "pay" and self.state["manual_payment"] == "authorized" and "pay" in grants:
                # A newly supplied grant must match the amount observed before pausing.
                self._check_receipt(page)
                self._permit(page)
                self.state.pop("manual_payment")
            elif stage == "receipt":
                self._check_receipt(page)
                self.state.pop("manual_payment")
                self.state.setdefault("used", []).append("pay")
                self.record.save("已核对同一账号的付款回执。")
                self.on_confirm("pay")
            else:
                raise Pause(ERRORS["payment-manual"])
        if stage == "terms" or page.get("manualTerms"):
            if page.get("manualTerms") or "terms" not in grants:
                self.state["manual_terms"] = True
                self.record.save("等待本人确认条款。")
                raise Pause(ERRORS["terms-manual"])
            if page.get("required") != "terms" or page.get("actionId") != "terms":
                raise Pause("无法唯一确认条款控件。")
        if stage == "pay" or page.get("required") == "pay" or page.get("actionId") == "pay":
            if "pay" in self.state.get("used", []):
                raise Unconfirmed("本次任务已执行过付款动作，已阻止重复提交。")
            if not page.get("amount") or page.get("currency") != "USD":
                raise Pause("应付金额或币种与本次授权不匹配。")
            if "pay" not in grants or page.get("manualPayment"):
                self.state["manual_payment"] = True
                self.state["payment_expected"] = {
                    k: page[k] for k in ("amount", "currency", "paymentReference") if k in page
                }
                self.record.save("等待本人完成一次性付款。")
                raise Pause(ERRORS["payment-manual"])
            if page.get("required") != "pay" or page.get("actionId") != "pay":
                raise Pause(ERRORS["amount-unconfirmed"])

    def _check_receipt_timeout(self) -> None:
        """A reload or page transition must not extend an outstanding write's deadline."""
        action = self.state.get("pending")
        if not action or action.startswith("nav:"):
            self._receipt_action = None
        elif action != self._receipt_action:
            self._receipt_action = action
            self._receipt_deadline = self.clock() + RECEIPT_WAIT_SECONDS
        elif self.clock() >= self._receipt_deadline:
            raise Unconfirmed(
                "上一步操作的回执在累计等待时限内未能确认，已保留原任务和提交意图，禁止重复提交。"
            )

    def _check_terms_progress(self, page: dict) -> None:
        if not self.state.get("manual_terms"):
            return
        stage = page["stage"]
        renewed = stage == "terms" and self.state["manual_terms"] == "authorized"
        if page.get("manualTerms") or (stage == "terms" and not renewed):
            raise Pause(ERRORS["terms-manual"])
        terms_completed = stage in TERMS_CONFIRMED_STAGES and (
            stage != "billing" or page.get("termsAccepted") is True
        )
        if not terms_completed and not renewed:
            raise Pause(
                "尚未读到条款确认后的明确业务结果，已保留人工确认标记和原现场，禁止自动返回或推进。"
            )

    def _select_account(self, page: dict, deadline: float) -> None:
        if (
            self.state.get("pending")
            or self.state.get("graph_pending")
            or self.state.get("manual_payment")
        ):
            raise Unconfirmed("上次操作尚无明确回执，不能切换账号，请核对原页面。")
        if self.selected_account and self.selected_account == page.get("documentId"):
            if self.clock() >= deadline:
                raise Pause("账号选择尚未切换，请核对原标签页，系统不会再次点击。")
            self._wait(0.5)
            return
        if (
            not self._params()["cid"]
            or self.mode == "create"
            or self.selected_account
            or not page.get("documentId")
        ):
            raise Pause(ERRORS["identity-ambiguous"])
        self.selected_account = page["documentId"]
        result = self.bridge.send(
            "page",
            documentId=page["documentId"],
            request={
                "action": "select-account",
                "mode": self.mode,
                "params": self._params(),
            },
        )
        if result.get("error") and result.get("error") != "page-changed":
            raise Pause(ERRORS.get(result["error"], ERRORS["identity-ambiguous"]))
        self._wait(1)

    def _await_signup_page(self, *, probe: bool) -> dict:
        if self.record.requires_tab:
            raise Unconfirmed("上次操作尚无明确回执或仍待人工确认，请核对原标签页。")
        deadline = self.clock() + SIGNUP_ENTRY_WAIT_SECONDS
        self.progress(self.record.stage, "正在等待 Ads 账号选择页切换到商家资料页面…")
        while self.clock() < deadline:
            self._wait(min(0.5, deadline - self.clock()))
            if self.clock() >= deadline:
                break
            if self.stop():
                raise Pause("已暂停，未执行下一步操作。")
            page = self._read(probe=True, allow_login=False)
            if self.stop():
                raise Pause("已暂停，未执行下一步操作。")
            if self.clock() >= deadline:
                break
            if waiting_for_signup(page, self.mode):
                continue
            stage, error = page.get("stage", "unknown"), page.get("error")
            if error and error not in TRANSIENT_READ_ERRORS and error != "page-changed":
                raise Pause(ERRORS.get(error, ERRORS["signup-entry-unexpected"]))
            if (
                page.get("manualVerification")
                or page.get("onPolicy")
                or stage not in {"loading", "unknown", "landing", "intro", "business"}
            ):
                raise Pause(ERRORS["signup-entry-unexpected"])
            if page.get("reason") == "unrecognized-origin":
                raise Pause(ERRORS["unrecognized-origin"])
            if stage != "business" or error or not page.get("documentId"):
                continue
            if probe:
                return page
            # Legacy flows also need the plan for this exact document. The
            # ordinary read may reload a localized signup page in English.
            planned = self._read(page=page, allow_login=False)
            if self.stop():
                raise Pause("已暂停，未执行下一步操作。")
            if self.clock() >= deadline:
                break
            if planned.get("manualVerification") or planned.get("onPolicy"):
                raise Pause(ERRORS["signup-entry-unexpected"])
            if self._same_page(page, planned) and planned.get("error") != "identity-missing":
                return planned
            if planned.get("stage") != "loading" and planned.get("error") not in (
                "page-changed",
                "identity-missing",
            ):
                raise Pause(ERRORS["page-changed"])
        raise Pause(ERRORS["signup-entry-timeout"])

    def _loop(self, *, first_page=None):
        editable = self.steps is not None
        deadline = self.clock() + PAGE_WAIT_SECONDS
        next_notice = self.clock() + 2
        attempts = 0
        actions = 0
        seen_progress = set()
        seen_stages = set()
        stage_actions = 0
        workspace_deadline = None
        while not self.stop():
            page = first_page if first_page is not None else self._read(probe=editable)
            first_page = None
            if self.stop():
                raise Pause("已暂停，未执行下一步操作。")
            if self.state.get("awaiting_person") or (
                page.get("manualVerification") and self.mode != "check"
            ):
                page = self._await_person(page)
                deadline = self.clock() + PAGE_WAIT_SECONDS
            self._check_receipt_timeout()
            if waiting_for_signup(page, self.mode):
                page = self._await_signup_page(probe=editable)
            stage, error = page.get("stage", "unknown"), page.get("error")
            if self.refreshing_document:
                if not page.get("documentId") or page["documentId"] == self.refreshing_document:
                    if self.clock() >= deadline:
                        raise Unconfirmed("审核状态页未重新加载，请核对当前环境。")
                    self._wait(0.5)
                    continue
                self.refreshing_document = None
            if error and error not in TRANSIENT_READ_ERRORS:
                raise Pause(ERRORS.get(error, "请核对当前页面和任务所需资料。"))
            if stage in {"loading", "unknown"} or error:
                detail = ERRORS.get(
                    error or page.get("reason"),
                    (
                        "验证页尚未显示明确的任务或审核状态。"
                        if page.get("onPolicy")
                        else "页面正在加载。"
                        if stage == "loading"
                        else "当前页面未匹配到已知步骤。"
                    ),
                )
                effective_deadline = deadline
                if workspace_deadline is not None:
                    effective_deadline = min(effective_deadline, workspace_deadline)
                if self.clock() >= effective_deadline:
                    if workspace_deadline is not None and workspace_deadline <= deadline:
                        raise Pause("无法进入广告客户验证页。")
                    raise Pause(detail + " 等待超时，已暂停并保留原任务。")
                if self.clock() >= next_notice:
                    if page.get("onPolicy") and self.record.stage != "ads_verification":
                        self._report("verification", detail)
                    self.progress(
                        self.record.stage,
                        f"{detail} 还将重试约 {int(effective_deadline - self.clock())} 秒。",
                    )
                    next_notice = self.clock() + 10
                self._wait(0.5)
                continue
            # A recognised non-workspace business step is the only way out of
            # the workspace entry phase; loading/unknown kept its deadline.
            if workspace_deadline is not None and stage != "workspace":
                workspace_deadline = None
            self._check_terms_progress(page)
            if stage == "manual":
                raise Pause(ERRORS["manual"])
            if stage == "accounts":
                self._select_account(page, deadline)
                continue
            refresh = self.resume_check and page.get("onPolicy") and not page.get("manualVerification")
            self._verify(
                page, observe=not refresh and not (self.state.get("pending") and stage in OUTCOMES)
            )
            if refresh:
                self.resume_check = False
                self._refresh(page)
                continue
            if self.state.get("pending", "").startswith("nav:") and not self._acknowledge(page):
                if self.clock() >= deadline:
                    raise Unconfirmed("上一导航步骤尚未确认切换，请核对原标签页，已阻止重复点击。")
                if self.clock() >= next_notice:
                    self.progress(self.record.stage, "正在等待原页面切换，不会重复点击。")
                    next_notice = self.clock() + 10
                self._wait(0.6)
                continue
            node = None
            if editable:
                position = self._graph_position()
                active = self.steps[position] if position < len(self.steps) else None
                matches = active is not None and self._matches(active, stage)
                if intent := self.state.get("graph_pending"):
                    if not matches or active["id"] != intent or self.mode == "check":
                        raise Unconfirmed("画布操作尚无明确结果，已阻止重复执行。")
                if self.state.get("pending") and not matches and not self._acknowledge(page):
                    if self.clock() >= deadline:
                        raise Unconfirmed("尚未确认上一步提交结果，已阻止重复提交。")
                    self._wait(0.6)
                    continue
                if (
                    stage == "workspace"
                    and self.mode != "check"
                    and matches
                    and position + 1 == len(self.steps)
                    and not self.state.get("pending")
                    and (self.state.get("graph_entered") or not active["data"].get("actions"))
                ):
                    self._report(stage, node=active)
                    self._complete_node(position + 1)
                    return GRAPH_COMPLETE
                if stage != "workspace" and (self.mode != "check" or self.review_only):
                    node = self._select_node(stage)
                    if node is None:
                        return GRAPH_COMPLETE
                    if stage not in OUTCOMES:
                        observed = page
                        page = self._read(node=node, page=observed)
                        if not self._same_page(observed, page):
                            if self.clock() >= deadline:
                                raise Pause("无法确认当前画布节点的页面，请核对原环境。")
                            self._wait(0.5)
                            continue
                        self._verify(page)
                        if node["label"] != "ads-action":
                            self.state["graph_entered"] = True
            node_id = node["id"] if node else ""
            if stage != self.last_stage or node_id != self.last_node:
                self.last_stage = stage
                self.last_node = node_id
                self._report(stage, node=node)
                if stage not in seen_stages:
                    seen_stages.add(stage)
                    stage_actions = 0
            # A changed reply or an alternating spinner does not renew this budget.
            progress = _page_progress(page)
            if progress not in seen_progress:
                if seen_progress:
                    attempts = 0
                    deadline = self.clock() + PAGE_WAIT_SECONDS
                    next_notice = self.clock() + 2
                seen_progress.add(progress)
            if page.get("needs"):
                observed = page
                page = self._read(stage, node=node, page=observed)
                if self.stop():
                    raise Pause("已暂停，未执行下一步操作。")
                if page.get("manualVerification"):
                    # Every read entry shares the same human verification
                    # readback: persist waiting, verify the same account/CID,
                    # require two stable identical outcomes on this document.
                    page = self._await_person(page)
                    deadline = self.clock() + PAGE_WAIT_SECONDS
                elif not self._same_page(observed, page):
                    if editable and self.clock() < deadline:
                        self._wait(0.5)
                        continue
                    raise Pause(ERRORS["page-changed"])
                self._verify(page)
                stage, error = page.get("stage", "unknown"), page.get("error")
            if page.get("error"):
                raise Pause(ERRORS.get(page["error"], "无法确认该步骤的表单或可用操作，已暂停。"))
            if page.get("needs"):
                raise Pause("缺少本步骤需要的任务资料，请补充后继续。")
            self._check_receipt_timeout()
            if not self._acknowledge(page):
                if self.clock() >= deadline:
                    raise Unconfirmed("尚未确认上一步提交结果，已阻止重复提交。")
                self._wait(0.6)
                continue
            if self.mode != "check":
                self._guard_authorization(page)
            if stage == "workspace":
                # Opening the policy/verification page has its own cumulative
                # budget. Workspace notification/avatar text changes must not
                # renew it.
                if workspace_deadline is None:
                    workspace_deadline = self.clock() + WORKSPACE_WAIT_SECONDS
                if self.clock() >= workspace_deadline:
                    raise Pause("无法进入广告客户验证页。")
                if not self.visited_policy:
                    self._open_policy(page)
                self._wait(0.6)
                continue
            if stage in OUTCOMES:
                if node and self._graph_position() + 1 < len(self.steps):
                    raise Pause("审核结果已出现，画布后续节点无法在当前页面执行。")
                self._verify(page)
                if stage == "reviewing":
                    result = self._review(page)
                    if not result:
                        deadline = min(self.state["review_until"], self.clock() + PAGE_WAIT_SECONDS)
                        continue
                    return result
                return self._check_result(page)
            if self.mode == "check":
                return self._check_result(page)
            explicit = node is not None and node["label"] == "ads-action"
            if explicit and page.get("operationDone") is True and not page.get("error"):
                if ADS_CONTROLS[node["data"]["control"]]["kind"] not in {"fill", "clear"}:
                    raise Unconfirmed("无法确认画布点击操作的结果。")
                if self._complete_node(self._graph_position() + 1):
                    return GRAPH_COMPLETE
                continue
            if self.state.get("graph_pending"):
                raise Unconfirmed("画布操作尚无明确结果，已阻止重复执行。")
            if stage == "created":
                self.state["created"] = True
                if node and self._graph_position() + 1 == len(self.steps):
                    self._complete_node(len(self.steps))
                    return GRAPH_COMPLETE
                self.record.save("已检测到 Google 账号创建回执。")
            if attempts >= 50 or stage_actions >= 50 or actions >= 240 or self.clock() >= deadline:
                # Slow Google forms and interactive verification must not end
                # the run or disconnect the extension. Keep the same page and
                # bridge alive, renew only the polling budget, and continue as
                # soon as the operator completes the next page state.
                self.progress(self.record.stage, "页面仍在处理，保持连接并继续等待下一步…")
                attempts = 0
                stage_actions = 0
                actions = 0
                deadline = self.clock() + PAGE_WAIT_SECONDS
                next_notice = self.clock() + 10
            attempts += 1
            stage_actions += 1
            actions += 1
            self._advance(page, node=node)
            if explicit and self._complete_node(self._graph_position() + 1):
                return GRAPH_COMPLETE
            self._check_receipt_timeout()
            self._wait(0.6)
        raise Pause("已按照停止请求暂停执行。")

    @staticmethod
    def _same_page(first, second):
        return (
            second.get("error") != "page-changed"
            and first.get("stage") == second.get("stage")
            and first.get("documentId") == second.get("documentId")
            and first.get("paymentDocument") == second.get("paymentDocument")
            and first.get("identityDocument") == second.get("identityDocument")
            and first.get("identityStep") == second.get("identityStep")
            and first.get("identityScope") == second.get("identityScope")
            and first.get("identityFields") == second.get("identityFields")
        )
