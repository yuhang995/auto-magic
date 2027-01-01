"""Keep a live Ads session in an explicitly owned HubStudio browser."""

import json
import re
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager, nullcontext, suppress
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import psutil
import websocket

from contracts.plugin_manifest import BRIDGE_PAGE

from . import storage
from .hubstudio import Environments, process_identity
from .storage import ClientError, Hold
from .workflows import bundle, transport

BRIDGE_URL = f"chrome-extension://{bundle.EXTENSION_ID}/{BRIDGE_PAGE}"
_LOAD_EXTENSION = "--load-extension="
_CONNECTION_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    TypeError,
    httpx.HTTPError,
    websocket.WebSocketException,
)
# Timeout pauses keep the already verified extension connection alive. The
# next resume of the same environment reuses it instead of disconnecting and
# opening a fresh bridge page.
_HELD_BRIDGES = {}


def _browser_endpoint(port: int) -> str:
    response = httpx.get(f"http://127.0.0.1:{port}/json/version", trust_env=False, timeout=3)
    response.raise_for_status()
    url = urlsplit(response.json()["webSocketDebuggerUrl"])
    if (
        url.scheme != "ws"
        or url.netloc != f"127.0.0.1:{port}"
        or not re.fullmatch(r"/devtools/browser/[a-f0-9-]{36}", url.path)
        or url.query
        or url.fragment
    ):
        raise ValueError("unexpected browser endpoint")
    return url.geturl()


def _owned_process(hold: Hold) -> psutil.Process:
    # An environment ID alone never grants control over an already open browser.
    if not hold.pid or not hold.created or process_identity(hold.pid, hold.marker) != hold.created:
        raise ClientError("请核对原浏览器实例是否仍在运行。")
    return psutil.Process(hold.pid)


def _loaded_extension(process: psutil.Process) -> str:
    args = [arg[len(_LOAD_EXTENSION) :] for arg in process.cmdline() if arg.startswith(_LOAD_EXTENSION)]
    if len(args) != 1 or not args[0]:
        raise ClientError("原实例加载了其他版本的扩展，请先核对。")
    return args[0]


def _recover_port(hold: Hold, extension: Path) -> int:
    try:
        process = _owned_process(hold)
        if _loaded_extension(process) != str(extension):
            raise ClientError("原实例加载了其他版本的扩展，请先核对。")
        endpoints = []
        for conn in process.net_connections(kind="tcp"):
            if conn.status != psutil.CONN_LISTEN or conn.laddr.ip != "127.0.0.1":
                continue
            try:
                _browser_endpoint(conn.laddr.port)
                endpoints.append(conn.laddr.port)
            except _CONNECTION_ERRORS:
                continue
        if len(endpoints) == 1 and process_identity(hold.pid, hold.marker) == hold.created:
            return endpoints[0]
    except psutil.Error:
        pass
    raise ClientError("无法确认原浏览器的连接，请核对环境后继续。")


def _socket(endpoint: str):
    return websocket.create_connection(
        endpoint, timeout=5, suppress_origin=True, redirect_limit=0, http_no_proxy=["127.0.0.1"]
    )


class Bridge:
    """CDP can only dispatch structured calls to a verified, extension-owned document."""

    def __init__(self, port: int, guard: Callable[[], None], version_name: str | None = None):
        self.guard = guard
        self.ws = None
        self.sequence = 0
        self.target = None
        self.editor = False
        self.port = port
        self.version_name = version_name or bundle.RUNTIME_VERSION
        guard()
        try:
            self._connect()
        except _CONNECTION_ERRORS:
            self.close()
            raise ClientError("无法连接开户扩展，请检查加载版本和调试端口。") from None

    def _connect(self):
        # The worker may be asleep after a long review. Creating an extension
        # page wakes it. We check its URL, runtime revision and entry point below.
        with closing(_socket(_browser_endpoint(self.port))) as browser:
            browser.send(
                json.dumps(
                    {
                        "id": 1,
                        "method": "Target.createTarget",
                        "params": {"url": BRIDGE_URL, "background": True},
                    }
                )
            )
            response = json.loads(browser.recv())
            self.target = response["result"]["targetId"]
        if not re.fullmatch(r"[0-9A-Fa-f]{32}", self.target):
            self.target = None
            raise ValueError
        self.ws = _socket(f"ws://127.0.0.1:{self.port}/devtools/page/{self.target}")
        expected = json.dumps(self.version_name)
        expression = (
            f"location.href === {json.dumps(BRIDGE_URL)} && typeof autoMagicAds === 'function'"
            f" && chrome.runtime.getManifest().version_name === {expected} && globalThis"
        )
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            self.sequence += 1
            try:
                obj = transport._request(
                    self.ws, self.sequence, "Runtime.evaluate", {"expression": expression}, 3
                )
                if obj.get("objectId"):
                    self.object_id = obj["objectId"]
                    return
            except (ValueError, KeyError):
                pass
            time.sleep(0.1)
        raise TimeoutError

    def send(self, op: str, **data) -> dict:
        # Re-check the process immediately before any action, including reads
        # carrying private fields. Never reissue a command after a lost reply.
        self.guard()
        if op == "admin":
            self.editor = True
        self.sequence += 1
        try:
            item = transport._request(
                self.ws,
                self.sequence,
                "Runtime.callFunctionOn",
                {
                    "objectId": self.object_id,
                    "functionDeclaration": "function (cmd) {return this.autoMagicAds(cmd);}",
                    "arguments": [{"value": {"op": op, **data}}],
                    "awaitPromise": True,
                    "returnByValue": True,
                },
                {"start": 80, "policy": 50}.get(op, 12),
            )
            result = item["value"]
            if not isinstance(result, dict):
                raise ValueError
            return result
        except _CONNECTION_ERRORS:
            raise transport.Unconfirmed("插件连接中断，请先核对原任务现场。") from None

    def close(self):
        if self.editor and self.ws is not None:
            with suppress(ClientError):
                self.send("end-editor")
        if self.ws is not None:
            self.ws.close(timeout=1)
        if self.target:
            with suppress(*_CONNECTION_ERRORS, ClientError):
                self.guard()
                httpx.get(
                    f"http://127.0.0.1:{self.port}/json/close/{self.target}", trust_env=False, timeout=2
                )

    def alive(self) -> bool:
        """Whether the extension-owned page and its CDP websocket are still open."""
        return self.ws is not None and bool(getattr(self.ws, "connected", False))


@contextmanager
def session(
    hub: Environments,
    code: str,
    *,
    resume_marker: str | None = None,
    expected_team: str | None = None,
    on_bind: Callable[[str], None] | None = None,
    require_existing: bool = False,
    check_cancelled: Callable[[], None] = lambda: None,
    progress: Callable[[str], None] = lambda _: None,
    trace: Callable = nullcontext,
    keep_alive: Callable[[], bool] = lambda: False,
) -> Iterator[tuple[Bridge, Hold]]:
    """Return a verified port and exclusive environment, keeping the session open on pause."""
    with hub.workflow(code):
        check_cancelled()
        hold = storage.holds(hub.data_dir).get(code)
        plugin = None
        if hold:

            def recover() -> int:
                nonlocal plugin
                progress("正在核对原浏览器进程、调试端口和扩展版本…")
                check_cancelled()
                with trace("extension.verify"):
                    try:
                        path = _loaded_extension(_owned_process(hold))
                    except psutil.Error:
                        raise ClientError("请核对原浏览器实例是否仍在运行。") from None
                    plugin = bundle.for_running_browser(hub.data_dir, path)
                return _recover_port(hold, plugin.path)

            try:
                if not resume_marker or hold.marker != resume_marker or hold.container_code != code:
                    raise ClientError("此环境已被占用，请从原任务继续，或先在 HubStudio 核对。")
                progress("正在等待 HubStudio 核对目标环境授权、团队和运行状态…")
                with trace("browser.resume"):
                    port = hub.resume_port(hold, recover, expected_team or "")
            except ClientError as exc:
                if require_existing:
                    raise transport.Unconfirmed(f"{exc} 上次提交结果待核对，禁止重提。") from None
                raise
        elif require_existing:
            raise transport.Unconfirmed("原环境已丢失，请核对上次操作，禁止另开环境重提。")
        else:
            with trace("extension.verify"):
                plugin = bundle.active(hub.data_dir)
                extension = plugin.path
                if str(extension).startswith(("\\\\", "//")) or any(
                    c in str(extension) for c in ',"\r\n'
                ):
                    raise ClientError("插件目录无效。")
            check_cancelled()

            def remember() -> None:
                check_cancelled()
                progress("正在等待 HubStudio 启动浏览器…")
                check_cancelled()
                if on_bind is not None:
                    opening = storage.holds(hub.data_dir).get(code)
                    if not opening:
                        raise ClientError("未能记录启动环境，本次未执行。")
                    on_bind(opening.marker)

            progress("正在等待 HubStudio 核对目标环境授权并打开浏览器…")
            with trace("browser.open"):
                hold, port = hub._open(
                    code, extension=extension, on_open=remember, expected_team=expected_team
                )
        if not hold or not port or plugin is None:
            raise ClientError("未能确认开户浏览器连接，请在 HubStudio 核对。")
        check_cancelled()
        progress("正在连接 Automa 扩展…")
        check_cancelled()

        def guard() -> None:
            hub.check_preview(code, port, expected=hold)

        key = (str(hub.data_dir), code)
        held = _HELD_BRIDGES.pop(key, None)
        bridge = None
        if held is not None:
            if held.alive() and held.port == port and held.version_name == plugin.version_name:
                bridge = held
                bridge.guard = guard
            else:
                with suppress(*_CONNECTION_ERRORS):
                    held.close()
        try:
            if bridge is None:
                with trace("extension.connect"):
                    bridge = Bridge(port, guard, plugin.version_name)
        except ClientError as exc:
            if require_existing:
                raise transport.Unconfirmed(f"{exc} 上次提交结果待核对，禁止重提。") from None
            raise
        try:
            yield bridge, hold
        finally:
            if keep_alive():
                _HELD_BRIDGES[key] = bridge
            else:
                with trace("extension.disconnect"):
                    bridge.close()
