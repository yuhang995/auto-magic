"""Shared Google Ads task input for the editor, local client, CLI and Excel importer."""

import base64
import ipaddress
import json
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path, PureWindowsPath
from urllib.parse import urlsplit

from .google_otp import normalize_otp_secret
from .storage import ClientError
from .tasks import sheets

MODES = {"create": "首次开户", "resume": "接续开户", "check": "仅检查状态", "api": "Ads API 接入"}
API_ACTIONS = {
    "create_project": "创建独立 Cloud 项目",
    "enable_api": "启用 Google Ads API",
    "apply_explorer": "申请 Explorer 权限",
    "create_service_account": "创建服务账号",
    "add_service_account_user": "添加服务账号到 Ads 用户",
}
ACTIONS = {
    "settings": "确认账号设置",
    "save_payment": "保存付款方式",
    "terms": "同意条款",
    "submit_billing": "提交账单资料",
    "submit_identity": "提交验证资料",
    "pay": "一次性付款",
}
ALL_ACTIONS = {**ACTIONS, **API_ACTIONS}
BILLING = {
    "name": "付款人姓名",
    "street": "账单街道",
    "city": "账单城市",
    "state": "账单州",
    "zip": "账单邮编",
    "card_number": "银行卡号",
    "expiry": "有效期 MM/YY",
    "cvv": "卡片安全码",
    "advisor_contact": "接受顾问联系",
    "email_promotions": "接受推广邮件",
}
IDENTITY = {
    "full_name": "法定姓名",
    "street": "居住街道",
    "city": "居住城市",
    "state": "居住州",
    "zip": "居住邮编",
    "dob": "出生日期 YYYY-MM-DD",
    "ssn": "SSN",
    "document_type": "证件类型",
    "front": "证件正面或护照",
    "back": "证件背面",
    "manages_others": "代管其他组织账号",
    "payer_self": "本人支付广告费",
    "eu_political": "投放欧盟政治广告",
}
BOOLEAN_FIELDS = {"manages_others", "payer_self", "eu_political", "advisor_contact", "email_promotions"}
DOCUMENTS = {"passport": "护照", "drivers_license": "驾照"}
REGION = {"country": "US", "timezone": "America/Los_Angeles", "currency": "USD"}
PROXY_TYPES = ("Socks5", "HTTP", "HTTPS")
ENVIRONMENT_FIELDS = {
    "name": "新环境名称",
    "group": "新环境分组",
    "email_password": "邮箱密码",
    "proxy_type": "代理类型",
    "proxy": "代理 IP 快捷输入",
    "proxy_host": "代理主机",
    "proxy_port": "代理端口",
    "proxy_username": "代理账号",
    "proxy_password": "代理密码",
    "otp_secret": "Google 2FA 密钥",
}
MODES_BY_LABEL = {label: key for key, label in MODES.items()}
MAX_ATTACHMENT = 8 * 1024 * 1024
MAX_JSON = 24 * 1024 * 1024
MAX_BULK_DATA = 64 * 1024 * 1024
# C0 controls, ASCII space and Unicode line separators can appear as blanks in the form.
_WEBSITE_PADDING = "".join(map(chr, range(0x21))) + "\u2028\u2029"


@dataclass(frozen=True)
class AdsRequest:
    task_id: str
    environment: str
    mode: str
    version: str = ""
    params: dict = field(default_factory=dict, repr=False)
    authorization: dict = field(default_factory=dict, repr=False)
    new_environment: dict = field(default_factory=dict, repr=False)


def _object(value, allowed, label):
    if not isinstance(value, dict) or set(value).difference(allowed):
        raise ClientError(f"{label}格式错误或包含不支持的字段。")
    return value


def _text(value, label, length=256):
    if not isinstance(value, str) or len(value) > length or not value.isprintable():
        raise ClientError(f"{label}请使用不超过 {length} 字符的单行文本。")
    return value.strip()


def _credential(value, label):
    # Whitespace can be part of a credential. Preserve it across imports and resume.
    if not isinstance(value, str) or len(value) > 2048 or not value.isprintable():
        raise ClientError(f"{label}请使用不超过 2048 字符的单行文本。")
    return value


def _proxy_host(value):
    host = _text(value, "代理主机", 255)
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
        if ":" not in host:
            raise ClientError("方括号仅适用于 IPv6 地址。")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        domain = host.removesuffix(".").lower()
        if (
            len(domain) > 253
            or re.fullmatch(r"[0-9.]+", domain)
            or not all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                for label in domain.split(".")
            )
        ):
            raise ClientError("请核对代理 IP 或主机名。") from None
        return domain
    if "%" in host:
        raise ClientError("代理 IP 请填写有效地址。")
    return str(address)


def is_ipv6_host(value: str) -> bool:
    try:
        ipaddress.IPv6Address(value.strip())
    except ValueError:
        return False
    return True


def _proxy_parts(data):
    host = data.get("proxy_host", "")
    port = data.get("proxy_port", "")
    username = data.get("proxy_username", "")
    password = data.get("proxy_password", "")
    shortcut = data.get("proxy", "")
    if shortcut != "":
        if host != "" or port != "":
            raise ClientError("代理快捷输入和单独的主机、端口只能选填一组。")
        if not isinstance(shortcut, str) or len(shortcut) > 4400:
            raise ClientError("请核对代理快捷输入格式。")
        if is_ipv6_host(shortcut):
            raise ClientError("IPv6 代理快捷输入请使用 [地址]:端口。")
        match = re.fullmatch(
            r"(\[[^\]]+\]|[^:]+):([0-9]{1,5})(?::([^:]+):(.+)|[ \t]*)",
            shortcut.strip("\r\n").lstrip(),
        )
        if not match:
            raise ClientError("代理格式为 主机:端口 或 主机:端口:账号:密码。")
        host, port, inline_user, inline_password = match.groups()
        if inline_user:
            if username != "" or password != "":
                raise ClientError("代理快捷输入已含账号和密码，请清空重复字段。")
            username, password = inline_user, inline_password
    host = _proxy_host(host)
    if isinstance(port, str) and re.fullmatch(r"[0-9]{1,5}", port.strip()):
        port = int(port)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ClientError("代理端口须为 1 至 65535 的整数。")
    username = _credential(username, "代理账号")
    password = _credential(password, "代理密码")
    if bool(username) != bool(password):
        raise ClientError("需要代理认证时请同时填写代理账号和密码。")
    return {
        "proxy_host": host,
        "proxy_port": port,
        "proxy_username": username,
        "proxy_password": password,
    }


def parse_proxy(value: str) -> dict:
    """Expand a pasted proxy using the same checks as file and JSON inputs."""
    return _proxy_parts({"proxy": value})


def _environment_settings(raw, environment, email):
    data = _object(raw, ENVIRONMENT_FIELDS, "新建环境")
    if not data:
        if not re.fullmatch("[0-9]{1,32}", environment):
            raise ClientError("请选择目标环境或提供新建环境的邮箱和代理。")
        return {}
    if environment:
        raise ClientError("已有环境 ID 和新建环境配置只能选择一种。")
    if not email:
        raise ClientError("新建环境需要指定 Google 邮箱。")
    name = _text(data.get("name", ""), "新环境名称", 60) or email
    if len(name) > 60:
        raise ClientError("邮箱超过 60 字符，请单独填写新环境名称。")
    group = _text(data.get("group", ""), "新环境分组", 48)
    if "/" in group or "\\" in group:
        raise ClientError("请核对新环境分组名称。")
    kind = _text(data.get("proxy_type", ""), "代理类型", 10) or "Socks5"
    proxy_type = next((value for value in PROXY_TYPES if kind.lower() == value.lower()), None)
    if not proxy_type:
        raise ClientError("代理类型仅支持 Socks5、HTTP 或 HTTPS。")
    raw_secret = _credential(data.get("otp_secret", ""), ENVIRONMENT_FIELDS["otp_secret"]).strip()
    otp_secret = normalize_otp_secret(raw_secret)
    if raw_secret and not otp_secret:
        raise ClientError("Google 2FA 密钥请填写验证器提供的 Base32 设置密钥。")
    return {
        "name": name,
        "group": group,
        "email_password": _credential(data.get("email_password", ""), "邮箱密码"),
        "proxy_type": proxy_type,
        **_proxy_parts(data),
        **({"otp_secret": otp_secret} if otp_secret else {}),
    }


def validate_new_environments(requests, row_numbers=None):
    """Prevent duplicate creations in a batch before making any HubStudio request."""
    emails = set()
    names = set()
    for index, request in enumerate(requests):
        if not request.new_environment:
            continue
        email = request.params["email"].casefold()
        name = request.new_environment["name"].casefold()
        number = row_numbers[index] if row_numbers else index + 1
        if email in emails:
            raise ClientError(f"第 {number} 行 · 新建环境的邮箱重复。")
        if name in names:
            raise ClientError(f"第 {number} 行 · 新建环境的名称重复。")
        emails.add(email)
        names.add(name)


def _image(value, label, directory):
    # A browser's JSON can only carry selected file bytes. File paths are accepted
    # from a native picker or relative to a local sheet explicitly opened by the user.
    if isinstance(value, dict):
        _object(value, {"mimeType", "data"}, label)
        data = value.get("data")
        if not isinstance(data, str) or len(data) > 4 * ((MAX_ATTACHMENT + 2) // 3):
            raise ClientError(f"{label}内容无效或超过 8 MiB。")
        try:
            raw = base64.b64decode(data, validate=True)
        except ValueError:
            raise ClientError(f"{label}图片编码无效。") from None
    else:
        try:
            if isinstance(value, Path):
                path = value
            elif directory and isinstance(value, str) and value:
                relative = PureWindowsPath(value)
                if relative.anchor or ".." in relative.parts or ":" in value:
                    raise ClientError(f"{label}只能填写任务文件目录内的相对路径。")
                path = directory.joinpath(*relative.parts).resolve(strict=True)
                if not path.is_relative_to(directory):
                    raise ClientError(f"{label}文件超出了任务文件所在目录。")
            else:
                raise ClientError(f"{label}请提供本机选择的图片。")
            if not path.is_file():
                raise ClientError(f"无法读取{label}。")
            with path.open("rb") as stream:
                raw = stream.read(MAX_ATTACHMENT + 1)
        except (OSError, ValueError, RuntimeError):
            raise ClientError(f"无法读取{label}。") from None
    if raw.startswith(b"\xff\xd8\xff") and raw.endswith(b"\xff\xd9"):
        mime = "image/jpeg"
    elif raw.startswith(b"\x89PNG\r\n\x1a\n") and raw.endswith(b"IEND\xaeB`\x82"):
        mime = "image/png"
    else:
        raise ClientError(f"{label}需要有效的 JPG 或 PNG 图片。")
    if len(raw) > MAX_ATTACHMENT or (isinstance(value, dict) and value.get("mimeType") != mime):
        raise ClientError(f"{label}类型不匹配或超过 8 MiB。")
    return {"mimeType": mime, "data": base64.b64encode(raw).decode("ascii")}


def _section(value, fields, label, directory):
    result = {}
    for name, raw in _object(value, fields, label).items():
        title = fields[name]
        if name in BOOLEAN_FIELDS:
            if type(raw) is not bool:
                raise ClientError(f"{title}请输入布尔值。")
            result[name] = raw
        elif name in ("front", "back"):
            result[name] = _image(raw, title, directory)
        elif text := _text(raw, title):
            result[name] = text
    return result


def _materials(params, directory):
    billing = _section(params.get("billing", {}), BILLING, "账单资料", directory)
    identity = _section(params.get("identity", {}), IDENTITY, "验证资料", directory)
    if "card_number" in billing:
        number = re.sub("[ -]", "", billing["card_number"])
        if not re.fullmatch("[0-9]{13,19}", number):
            raise ClientError("银行卡号格式错误。")
        billing["card_number"] = number
    if "expiry" in billing and not re.fullmatch(r"(0[1-9]|1[0-2])/[0-9]{2}", billing["expiry"]):
        raise ClientError("有效期格式应为 MM/YY。")
    if "cvv" in billing and not re.fullmatch("[0-9]{3,4}", billing["cvv"]):
        raise ClientError("卡片安全码格式错误。")
    if "dob" in identity:
        try:
            valid = date.fromisoformat(identity["dob"])
        except ValueError:
            raise ClientError("出生日期格式应为 YYYY-MM-DD。") from None
        if valid.isoformat() != identity["dob"] or valid >= date.today():
            raise ClientError("出生日期无效。")
    if "ssn" in identity:
        digits = identity["ssn"].replace("-", "")
        if not re.fullmatch("[0-9]{4}|[0-9]{9}", digits):
            raise ClientError("SSN 需要四位或九位数字。")
        identity["ssn"] = digits
    if "document_type" in identity and identity["document_type"] not in DOCUMENTS:
        raise ClientError("证件类型仅支持驾照或护照。")
    if ("front" in identity or "back" in identity) and "document_type" not in identity:
        raise ClientError("提供图片时请指定证件类型。")
    if identity.get("document_type") == "passport" and "back" in identity:
        raise ClientError("护照只需要一张图片。")
    return billing, identity


def _authorization(value):
    auth = _object(value, {"actions", "amount", "currency"}, "任务预授权")
    actions = auth.get("actions", [])
    if not isinstance(actions, list) or any(
        not isinstance(a, str) or a not in ALL_ACTIONS for a in actions
    ):
        raise ClientError("预授权动作无效。")
    if len(set(actions)) != len(actions):
        raise ClientError("同一任务的授权动作不能重复。")
    result = {"actions": list(actions)}
    if "pay" in actions:
        amount = _text(auth.get("amount"), "授权金额", 16)
        if auth.get("currency") != "USD" or not re.fullmatch(
            r"(?:0|[1-9][0-9]*)(?:\.[0-9]{1,2})?", amount
        ):
            raise ClientError("付款须指定 USD 和最多两位小数的金额。")
        if Decimal(amount) <= 0:
            raise ClientError("授权金额必须大于零。")
        result.update(amount=format(Decimal(amount), ".2f"), currency="USD")
    elif "amount" in auth or "currency" in auth:
        raise ClientError("请先指定一次性付款授权，再填写授权金额和币种。")
    return result


def _website(value):
    if not isinstance(value, str):
        raise ClientError("网站地址请使用文本。")
    url = value.strip(_WEBSITE_PADDING)
    if len(url) > 2048:
        raise ClientError("网站地址不能超过 2048 个字符。")
    # urlsplit silently removes embedded tabs and line breaks.
    if not url.isprintable():
        raise ClientError("网站地址含有换行或其他不可打印字符，请填写单行网址。")
    if "://" not in url:
        url = "https://" + url
    try:
        parsed = urlsplit(url)
        valid = (
            parsed.scheme in ("http", "https")
            and "." in (parsed.hostname or "").strip(".")
            and parsed.username is None
            and parsed.password is None
            and (parsed.port is None or parsed.port > 0)
            and not re.search(r"\s|\\", url)
        )
    except ValueError:
        valid = False
    if not valid:
        raise ClientError("请填写有效的 HTTP 或 HTTPS 网站地址。")
    return parsed._replace(path=parsed.path or "/").geturl()


def parse_request(raw: dict, *, directory: Path | None = None) -> AdsRequest:
    """Validate one task. Only a local file loader may supply its base directory."""
    _object(
        raw,
        {"task_id", "environment", "new_environment", "mode", "version", "params", "authorization"},
        "任务",
    )
    task_id = _text(raw.get("task_id", ""), "任务编号", 64)
    environment = _text(raw.get("environment", ""), "环境 ID", 32)
    mode = _text(raw.get("mode", ""), "任务模式")
    version = _text(raw.get("version", ""), "工作流版本", 64)
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}", task_id):
        raise ClientError("请填写唯一任务编号，可用英文、数字、下划线、点和连字符，首位须为字母或数字。")
    if mode not in MODES:
        raise ClientError("任务模式应为 create、resume、check 或 api。")
    if version and not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ClientError("工作流版本应为数字版本号，例如 1.0.0。")
    data = _object(
        raw.get("params", {}),
        {"email", "cid", "website_url", "billing", "identity", "api_project", *REGION},
        "任务参数",
    )
    email = _text(data.get("email", ""), "Google 邮箱", 254).lower()
    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise ClientError("Google 邮箱格式错误。")
    new_environment = _environment_settings(raw.get("new_environment", {}), environment, email)
    cid = _text(data.get("cid", ""), "Ads CID", 12)
    if cid and not re.fullmatch(r"[0-9]{10}|[0-9]{3}-[0-9]{3}-[0-9]{4}", cid):
        raise ClientError("Ads CID 需要十位数字。")
    if not email and not cid:
        raise ClientError("请填写目标 Google 邮箱或 Ads CID。")
    if mode == "create" and not (email and data.get("website_url")):
        raise ClientError("首次开户需要指定 Google 邮箱和网站地址。")
    params = {"email": email, "cid": cid.replace("-", "")}
    auth = _authorization(raw.get("authorization", {}))
    project = _text(data.get("api_project", ""), "Cloud 项目 ID", 30)
    grants = set(auth["actions"])
    if project or mode == "api" or grants.intersection(API_ACTIONS):
        if mode == "check" or not email:
            raise ClientError("API 接入需要 Google 邮箱，请选择开户或 Ads API 接入模式。")
        if project != "new" and not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", project):
            raise ClientError("请填写明确的 Cloud 项目 ID，或用 new 指定新项目。")
        if ("create_project" in grants) != (project == "new"):
            raise ClientError("只有 new 项目需要并允许授权创建独立 Cloud 项目。")
        params["api_project"] = project
    if mode == "api":
        if grants.difference(API_ACTIONS) or any(data.get(k) for k in set(data) - set(params)):
            raise ClientError("独立 API 任务仅接受邮箱、CID、项目和 API 专属授权。")
        return AdsRequest(task_id, environment, mode, version, params, auth, new_environment)
    if mode == "check":
        if auth["actions"] or data.get("billing") or data.get("identity") or data.get("website_url"):
            raise ClientError("仅检查状态时请移除提交授权、网站、账单和验证资料。")
    else:
        if any(data.get(key, value) != value for key, value in REGION.items()):
            raise ClientError("本流程仅支持美国、洛杉矶时区和 USD。")
        params.update(REGION)
        if data.get("website_url"):
            params["website_url"] = _website(data["website_url"])
        billing, identity = _materials(data, directory)
        params.update(billing=billing, identity=identity)
    return AdsRequest(task_id, environment, mode, version, params, auth, new_environment)


# Keep the task key and target first. Only fields actually supplied by each
# row are materialized; an empty consent column grants no action.
_TASK_COLUMNS = {
    "task_id": "任务编号",
    "environment": "环境ID",
    "mode": "任务模式",
    "params.email": "Google 邮箱",
    "params.cid": "Ads CID",
    "params.website_url": "网站地址",
}
_DETAIL_COLUMNS = {
    **{f"params.billing.{key}": title for key, title in BILLING.items()},
    **{f"params.identity.{key}": title for key, title in IDENTITY.items()},
    **{f"allow.{key}": f"授权 · {title}" for key, title in ACTIONS.items()},
    "authorization.amount": "付款授权金额",
    "authorization.currency": "付款授权币种",
}
_LEGACY_COLUMNS = {**_TASK_COLUMNS, **_DETAIL_COLUMNS}
_ENV_COLUMNS = {
    **_TASK_COLUMNS,
    **{
        f"new_environment.{key}": title
        for key, title in ENVIRONMENT_FIELDS.items()
        if key != "otp_secret"
    },
    **_DETAIL_COLUMNS,
}
_API_COLUMNS = {
    "params.api_project": "Cloud 项目 ID（可选）",
    **{f"allow.{key}": f"授权 · {title}" for key, title in API_ACTIONS.items()},
}
_INTEGRATED_COLUMNS = {**_ENV_COLUMNS, **_API_COLUMNS}
_COLUMNS = {**_INTEGRATED_COLUMNS, "new_environment.otp_secret": ENVIRONMENT_FIELDS["otp_secret"]}
# Preserve historical header layouts, never infer grants by column position alone.
_LAYOUTS = (
    _COLUMNS,
    _INTEGRATED_COLUMNS,
    _ENV_COLUMNS,
    {**_LEGACY_COLUMNS, **_API_COLUMNS},
    _LEGACY_COLUMNS,
)
_CREDENTIAL_COLUMNS = {
    "new_environment.proxy_username",
    "new_environment.proxy_password",
    "new_environment.email_password",
    "new_environment.otp_secret",
}


def write_template(path: Path):
    from openpyxl import Workbook
    from openpyxl.comments import Comment
    from openpyxl.styles import Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation

    if path.suffix.lower() != ".xlsx":
        raise ClientError("模板文件名需要使用 .xlsx 后缀。")
    book = Workbook()
    sheet = book.active
    sheet.title = "Google Ads"
    sheet.freeze_panes = "D2"
    sheet.append(list(_COLUMNS.values()))
    sheet.row_dimensions[1].height = 28
    for key, cell in zip(_COLUMNS, sheet[1], strict=True):
        column = sheet.column_dimensions[cell.column_letter]
        column.width = max(19, len(cell.value) * 2 + 3)
        column.number_format = "@"
        cell.font = Font(color="FFFFFF", bold=True)
        color = "89602B" if key.startswith(("allow.", "authorization.")) else "087A70"
        if key.startswith("new_environment."):
            color = "285A91"
        cell.fill = PatternFill("solid", fgColor=color)
        field_name = key.split(".")[-1]
        options = ()
        hint = key
        if key == "environment":
            hint = "使用已有环境时只填环境 ID。新建时留空，填写 Google 邮箱及蓝色代理列。"
        elif key == "params.api_project":
            hint = "已有项目 ID，或填 new 并授权创建。留空跳过 API。"
        elif key == "new_environment.name":
            hint = "仅新建环境时填写，留空时用 Google 邮箱命名，最多 60 字符。"
        elif key == "new_environment.group":
            hint = "选填 HubStudio 中已有的分组名称。"
        elif key == "new_environment.email_password":
            hint = "选填。提供时将关联 Gmail 账号，请妥善保管含密码的文件。"
        elif key == "new_environment.otp_secret":
            hint = "选填验证器的 Base32 设置密钥，请妥善保管含密钥的文件。"
        elif key == "new_environment.proxy_type":
            hint = "新建环境时默认 Socks5。"
            options = PROXY_TYPES
        elif key == "new_environment.proxy":
            hint = "主机:端口 或 主机:端口:账号:密码。也可留空，改填右侧独立代理字段。"
        elif key == "mode":
            options = tuple(MODES.values())
        elif field_name == "document_type":
            options = tuple(DOCUMENTS.values())
        elif field_name in ("front", "back"):
            hint = "相对于此工作簿所在文件夹的 JPG 或 PNG 路径，最大 8 MiB。"
        elif field_name in BOOLEAN_FIELDS or key.startswith("allow."):
            options = ("是", "否")
            if key.startswith("allow."):
                hint = "选“是”仅授权本次任务执行这一项。空白与“否”均为未授权。"
        elif field_name == "currency":
            options = ("USD",)
        elif key == "task_id":
            hint = "为每项独立业务填写唯一编号。接续原任务请从执行记录操作。"
        cell.comment = Comment(hint, "Auto Magic")
        if options:
            rule = DataValidation(type="list", formula1='"' + ",".join(options) + '"', allow_blank=True)
            rule.showErrorMessage = True
            rule.error = "请选择列表中的内容。"
            sheet.add_data_validation(rule)
            rule.add(f"{cell.column_letter}2:{cell.column_letter}{sheets.MAX_JOBS + 1}")
    book.save(path)


def _boolean(value, field_name):
    if value in ("是", "true"):
        return True
    if value in ("否", "false"):
        return False
    raise ClientError(f"{_COLUMNS[field_name]}请填写“是”或“否”。")


def _from_row(cells, columns):
    if any(cells[len(columns) :]):
        raise ClientError("请移除多出的列。")
    raw = {"authorization": {"actions": []}}
    for path, cell in zip(columns, cells):
        value = cell if path in _CREDENTIAL_COLUMNS else cell.strip()
        if not value:
            continue
        if path.startswith("allow."):
            if _boolean(value, path):
                raw["authorization"]["actions"].append(path.removeprefix("allow."))
            continue
        *keys, name = path.split(".")
        parent = raw
        for key in keys:
            parent = parent.setdefault(key, {})
        if name in BOOLEAN_FIELDS:
            value = _boolean(value, path)
        elif name == "mode":
            value = MODES_BY_LABEL.get(value, value)
        elif name == "document_type":
            value = next((k for k, v in DOCUMENTS.items() if v == value), value)
        parent[name] = value
    return raw


def _sheet_rows(data):
    for row_number, cells in enumerate(sheets._excel(data), 1):
        if row_number == 1:
            while cells and not cells[-1]:
                cells.pop()
            columns = next((layout for layout in _LAYOUTS if cells == list(layout.values())), None)
            if columns is None:
                raise ClientError("请使用 Google Ads 专用任务模板并保留表头。")
        elif row_number > 10_000:
            raise ClientError("表格行数过多，请删除多余的空行。")
        elif any(c.strip() for c in cells):
            try:
                yield row_number, _from_row(cells, columns)
            except ClientError as exc:
                raise ClientError(f"第 {row_number} 行 · {exc}") from None


def _validate_rows(rows, directory):
    requests = []
    row_numbers = []
    seen = set()
    attachment_bytes = 0
    for number, row in rows:
        if len(requests) >= sheets.MAX_JOBS:
            raise ClientError(f"每批最多 {sheets.MAX_JOBS} 项任务，请分批导入。")
        try:
            request = parse_request(row, directory=directory)
            if request.task_id in seen:
                raise ClientError("本批次任务编号重复。")
            seen.add(request.task_id)
            identity = request.params.get("identity", {})
            for side in ("front", "back"):
                attachment_bytes += len(identity.get(side, {}).get("data", ""))
            if attachment_bytes > MAX_BULK_DATA:
                raise ClientError("本批次图片编码后超过 64 MiB，请分批导入。")
            requests.append(request)
            row_numbers.append(number)
        except ClientError as exc:
            raise ClientError(f"第 {number} 行 · {exc}") from None
    if not requests:
        raise ClientError("没有任务，请至少提供一条记录。")
    validate_new_environments(requests, row_numbers)
    return requests


def load_sheet_bytes(data: bytes, *, directory: Path | None = None) -> list[AdsRequest]:
    if len(data) > sheets.MAX_BYTES:
        raise ClientError("表格超过 2 MiB，请分批导入。")
    try:
        return _validate_rows(_sheet_rows(data), directory)
    except ClientError:
        raise
    except Exception:
        raise ClientError("无法读取 Excel 文件，请核对工作簿格式。") from None


def editor_row(data: bytes, number: int, attachments: dict) -> AdsRequest:
    """Read exactly the selected draft row. Browser filenames confer no local filesystem access."""
    if len(data) > sheets.MAX_BYTES or type(number) is not int or not 1 <= number <= sheets.MAX_JOBS:
        raise ClientError("请选择 2 MiB 以内的工作簿和有效的任务序号。")
    try:
        row = next(
            (item for index, (_, item) in enumerate(_sheet_rows(data), 1) if index == number), None
        )
        if row is None:
            raise ClientError("未找到所选序号的任务。")
        identity = row.get("params", {}).get("identity", {})
        for side in ("front", "back"):
            expected = identity.get(side)
            if not expected:
                continue
            file = attachments.get(side)
            if not file or file.get("name") != PureWindowsPath(expected).name:
                raise ClientError(f"请手动选择与表格中{IDENTITY[side]}文件名匹配的图片。")
            identity[side] = {"mimeType": file["mimeType"], "data": file["data"]}
        return parse_request(row)
    except ClientError:
        raise
    except Exception:
        raise ClientError("无法读取 Excel 任务，请核对所选行。") from None


def _unique_keys(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ClientError("JSON 含有重复的字段名。")
        obj[key] = value
    return obj


def parse_json_tasks(text: str, *, directory: Path | None = None) -> list[AdsRequest]:
    if len(text) > MAX_JSON:
        raise ClientError("JSON 过大，请分批导入。")
    try:
        parsed = json.loads(text, object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError):
        raise ClientError("请提供有效的 JSON 任务对象或任务数组。") from None
    rows = parsed if isinstance(parsed, list) else [parsed]
    return _validate_rows(enumerate(rows, 1), directory)


def load_tasks(path: Path) -> list[AdsRequest]:
    if path.suffix.lower() not in (".json", ".xlsx"):
        raise ClientError("请选择 Google Ads 的 Excel 或 JSON 文件。")
    try:
        directory = path.resolve(strict=True).parent
        with path.open("rb") as stream:
            if path.suffix.lower() == ".xlsx":
                return load_sheet_bytes(stream.read(sheets.MAX_BYTES + 1), directory=directory)
            data = stream.read(MAX_JSON + 1)
            if len(data) > MAX_JSON:
                raise ClientError("JSON 文件超过 24 MiB，请分批导入。")
            return parse_json_tasks(data.decode("utf-8-sig"), directory=directory)
    except (OSError, ValueError, RuntimeError):
        raise ClientError("无法读取文件，请核对本机文件权限和编码。") from None
