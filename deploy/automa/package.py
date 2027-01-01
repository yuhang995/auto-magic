"""Prepare a reproducible local preview from a pinned Automa source snapshot."""

import hashlib
import io
import json
import shutil
import subprocess
import tarfile
import tempfile
import zipfile
from pathlib import Path

import httpx

from contracts.ads_catalog import ADS_CONTROLS

from . import guide

VERSION = "1.29.12"
REVISION = "0.3.18"
NAME = "Auto Magic · Automa 本机预览"
UPSTREAM = (
    f"https://github.com/AutomaApp/automa/releases/download/v{VERSION}/automa-chrome-v{VERSION}.zip"
)
SHA256 = "509421fd6179e7470995a2a74cc42f9d5e0375e9afc21e74a6c16bbd415430a8"
COMMIT = "98148ca6df831db70d9105b26c913ca7f7755ece"
TARBALL = f"https://codeload.github.com/AutomaApp/automa/tar.gz/{COMMIT}"
SOURCE_HASH = "1609129ad57ec40b9acbd098ea057fe1f424280d438a1f8761c11ff87e4cefed"
ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / "extension"
CACHE = Path("build/automa")
OUTPUT = Path("dist/automa")
PACKAGE = f"auto-magic-preview-{REVISION}.zip"
WORKFLOW = SOURCE / "preview.automa.json"
HOST = "127.0.0.1"
PORT = 18763
PREVIEW = "/auto-magic/preview"
ORIGIN = f"http://{HOST}:{PORT}"
URL = ORIGIN + PREVIEW
WEB_URL = "https://forms.example.test" + PREVIEW


def download(archive: Path, url: str, digest: str) -> bytes:
    if archive.exists():
        data = archive.read_bytes()
    else:
        response = httpx.get(url, follow_redirects=True, timeout=60)
        response.raise_for_status()
        data = response.content
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Automa 官方文件的 SHA-256 不匹配，停止加载。")
    if not archive.exists():
        archive.parent.mkdir(exist_ok=True, parents=True)
        archive.write_bytes(data)
    return data


def manifest(original: dict) -> dict:
    if (original["name"], original["version"], original["manifest_version"]) != ("Automa", VERSION, 3):
        raise ValueError("Automa 版本或清单不匹配。")
    return {
        "manifest_version": 3,
        "name": NAME,
        "key": "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAv1VL2dMT56/MmzBNaMcUDe4Iqb+C/FRl7EVc1GAOa7UjOjGJ1MUPKAvSZSs7gMgIXBcigntg7QnzewkBNPBlKwuVrBXC7xugWHi3cp2+BFEaFwiVTphb76uODovSI/3LvJrhcFnxogSxxdtcqJS2KFLx5UyFG1/lWRlZmzlc0k+dJWWhxDo6bu6biDmXjIl4ND/EEbVk+mf+iZuEm0mGpDALyQ3sgWUacdYFKE12dYxVyIW3fw1YHavwIsg6HOiDrEa/ZXgQNR+Y2yEtL7PKN53Um+07E98UGpJs5K3we3Q9Xy4gES53KhGjXJ3cglZAyOe5xVRB2cQeUhv7V8jKTwIDAQAB",
        "version": VERSION,
        "version_name": f"{VERSION} / Auto Magic {REVISION}",
        "description": "Auto Magic 自部署工作流，支持 Gmail 和 Google Ads 界面操作。",
        "minimum_chrome_version": original["minimum_chrome_version"],
        "action": {**original["action"], "default_popup": "auto-magic.html"},
        "background": original["background"],
        "icons": original["icons"],
  "permissions": ["alarms", "storage", "offscreen", "webNavigation", "debugger"],
        "content_scripts": [
            {
                "matches": [f"http://{HOST}{PREVIEW}", WEB_URL],
                "include_globs": [URL, WEB_URL],
                "js": ["contentScript.bundle.js"],
                "run_at": "document_start",
                "all_frames": False,
            },
            {
                "matches": ["https://mail.google.com/mail/*"],
                "js": ["gmailLanguage.bundle.js"],
                "run_at": "document_idle",
                "all_frames": False,
            },
            {
                "matches": [
                    "https://accounts.google.com/v2/signin/*",
                    "https://accounts.google.com/v3/signin/*",
                    "https://accounts.google.com/signin/*",
                ],
                "js": ["google-login.js"],
                "run_at": "document_idle",
                "all_frames": False,
            },
            {
                "matches": [
                    "https://ogs.google.com/u/*/widget/app*",
                    "https://ogs.google.com/widget/app*",
                ],
                "js": ["googleAdsMenu.bundle.js"],
                "run_at": "document_idle",
                "all_frames": True,
            },
            {
                "matches": ["https://ads.google.com/aw/preferences*"],
                "js": ["adsLanguage.bundle.js"],
                "run_at": "document_idle",
                "all_frames": False,
            },
            {
                "matches": [
                    "https://ads.google.com/aw/campaigns*",
                    "https://ads.google.com/aw/overview*",
                    "https://ads.google.com/aw/accountoverview*",
                ],
                # Ads opens the campaign wizard with a same-document route change.
                "js": ["adsCampaign.bundle.js", "adsOnboarding.bundle.js"],
                "run_at": "document_idle",
                "all_frames": False,
            },
            {
                "matches": [
                    "https://ads.google.com/",
                    "https://ads.google.com/signup*",
                    "https://ads.google.com/aw/signup/*",
                    "https://ads.google.com/aw/signup",
                    "https://ads.google.com/aw/policy/account*",
                    "https://ads.google.com/aw/campaigns*",
                    "https://ads.google.com/aw/overview*",
                    "https://ads.google.com/aw/accountoverview*",
                    "https://ads.google.com/nav/selectaccount*",
                    "https://business.google.com/*/google-ads/*",
                ],
                "js": ["adsSignup.bundle.js"],
                "run_at": "document_idle",
                "all_frames": False,
            },
            {
                "matches": [
                    "https://pay.google.com/*",
                    "https://payments.google.com/*",
                ],
                "js": ["adsSignup.bundle.js"],
                "run_at": "document_idle",
                "all_frames": True,
            },
            {
                "matches": [
                    "https://ads.google.com/aw/accountaccess/users*",
                    "https://console.cloud.google.com/projectcreate*",
                    "https://console.cloud.google.com/iam-admin/serviceaccounts*",
                ],
                "js": ["ads-context.js", "ads-api-setup.js"],
                "run_at": "document_idle",
                "all_frames": False,
            },
            {
                "matches": [
                    "https://console.cloud.google.com/apis/library/googleads.googleapis.com*",
                    "https://console.cloud.google.com/apis/api/googleads.googleapis.com/metrics*",
                    "https://console.cloud.google.com/google/ads-apis/overview*",
                ],
                "js": ["ads-context.js", "ads-cloud.js"],
                "run_at": "document_idle",
                "all_frames": False,
            },
        ],
        "sandbox": original["sandbox"],
        "content_security_policy": {
            "extension_pages": "default-src 'self'; object-src 'none'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; connect-src 'self'",
        },
    }


def compile_source(root: Path):
    """Run only the explicit build. The commercial directory isn't extracted."""
    source = download(CACHE / f"{COMMIT}.tar.gz", TARBALL, SOURCE_HASH)
    with tarfile.open(fileobj=io.BytesIO(source)) as tar:
        members = [i for i in tar if "business" not in Path(i.name).parts]
        tar.extractall(root, members=members, filter="data")
    tree = root / f"automa-{COMMIT}"
    # The pinned source tarball uses LF even on a Windows checkout with autocrlf.
    patch = (ROOT / "preview.patch").read_bytes().replace(b"\r\n", b"\n")
    subprocess.run(["git", "apply", "--no-index", "-"], input=patch, cwd=tree, check=True)

    def copy_overlay(source: Path, target: Path) -> None:
        target.write_bytes(source.read_bytes().replace(b"\r\n", b"\n"))

    copy_overlay(ROOT / "overlay/preview.js", tree / "src/content/preview.js")
    copy_overlay(ROOT / "overlay/gmail-language-page.js", tree / "src/content/gmail-language-page.js")
    copy_overlay(ROOT / "overlay/gmail-language.js", tree / "src/workflowEngine/gmail-language.js")
    copy_overlay(ROOT / "overlay/google-ads.js", tree / "src/workflowEngine/google-ads.js")
    copy_overlay(ROOT / "overlay/ads-language.js", tree / "src/workflowEngine/ads-language.js")
    copy_overlay(ROOT / "overlay/ads-language-page.js", tree / "src/content/ads-language-page.js")
    copy_overlay(ROOT / "overlay/ads-campaign.js", tree / "src/workflowEngine/ads-campaign.js")
    copy_overlay(ROOT / "overlay/ads-campaign-page.js", tree / "src/content/ads-campaign-page.js")
    copy_overlay(ROOT / "overlay/ads-onboarding.js", tree / "src/workflowEngine/ads-onboarding.js")
    copy_overlay(ROOT / "overlay/ads-onboarding-page.js", tree / "src/content/ads-onboarding-page.js")
    copy_overlay(
        ROOT / "overlay/handlerAdsBusinessOnboarding.js",
        tree / "src/workflowEngine/blocksHandler/handlerAdsBusinessOnboarding.js",
    )
    copy_overlay(
        ROOT / "overlay/handlerAdsOpenCampaign.js",
        tree / "src/workflowEngine/blocksHandler/handlerAdsOpenCampaign.js",
    )
    copy_overlay(
        ROOT / "overlay/handlerAdsLanguage.js",
        tree / "src/workflowEngine/blocksHandler/handlerAdsLanguage.js",
    )
    copy_overlay(ROOT / "overlay/google-ads-menu.js", tree / "src/content/google-ads-menu.js")
    copy_overlay(
        ROOT / "overlay/google-ads-background.js", tree / "src/background/google-ads-background.js"
    )
    copy_overlay(
        ROOT / "overlay/handlerGmailOpenAds.js",
        tree / "src/workflowEngine/blocksHandler/handlerGmailOpenAds.js",
    )
    copy_overlay(
        ROOT / "overlay/handlerGmailLanguage.js",
        tree / "src/workflowEngine/blocksHandler/handlerGmailLanguage.js",
    )
    copy_overlay(ROOT / "overlay/preview-policy.js", tree / "src/workflowEngine/preview-policy.js")
    copy_overlay(ROOT / "overlay/desktop.js", tree / "src/background/desktop.js")
    copy_overlay(ROOT / "overlay/run-preview.js", tree / "src/offscreen/run-preview.js")
    for name in ("ads-signup.js", "ads-signup-page.js", "google-account-email.js"):
        copy_overlay(ROOT / "overlay" / name, tree / "src/content" / name)
    copy_overlay(ROOT / "overlay/ads-editor.js", tree / "src/service/renderer/ads-editor.js")
    copy_overlay(
        ROOT / "overlay/EditAdsStep.vue", tree / "src/components/newtab/workflow/edit/EditAdsStep.vue"
    )
    (tree / "src/utils/ads-actions.json").write_text(
        json.dumps(ADS_CONTROLS, ensure_ascii=False, sort_keys=True), encoding="utf-8"
    )
    npm = shutil.which("npm")
    node = shutil.which("node")
    if not npm or not node:
        raise ValueError("构建需要 Node.js 和 npm。")
    subprocess.run(
        [
            npm,
            "exec",
            "--yes",
            "--package=pnpm@9.15.9",
            "--",
            "pnpm",
            "install",
            "--frozen-lockfile",
            "--ignore-scripts",
            "--reporter=append-only",
        ],
        cwd=tree,
        check=True,
    )
    subprocess.run([node, "utils/build-local.js"], cwd=tree, check=True)
    return tree


def write_zip(target: Path, files: dict[str, bytes]):
    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target, "w") as package:
        for name, content in sorted(files.items()):
            # Normalize ZIP headers across Unix/Windows and avoid differences
            # between OS zlib builds in the installed extension.
            info = zipfile.ZipInfo(name)
            info.create_system = 3
            package.writestr(info, content, compress_type=zipfile.ZIP_STORED)
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    target.with_suffix(".zip.sha256").write_text(f"{digest}  {target.name}\n", encoding="ascii")


def build(output: Path = OUTPUT) -> Path:
    target = output / PACKAGE
    with tempfile.TemporaryDirectory(prefix="am-automa-") as root:
        tree = compile_source(Path(root))
        compiled = tree / "build"
        files = {
            p.relative_to(compiled).as_posix(): p.read_bytes()
            for p in compiled.rglob("*")
            if p.is_file()
        }
        config = manifest(json.loads(files["manifest.json"]))
        files["manifest.json"] = json.dumps(config, ensure_ascii=True, indent=2).encode("ascii")
        for name in (
            "auto-magic.html",
            "auto-magic.js",
            "ads-bridge.js",
            "google-login.js",
            "ads-context.js",
            "ads-api-setup.js",
            "ads-cloud.js",
            "ads-onboarding.automa.json",
            "form.html",
            "form.js",
            WORKFLOW.name,
            "grouped.automa.json",
        ):
            files[name] = (SOURCE / name).read_bytes().replace(b"\r\n", b"\n")
        diagram = guide.DIAGRAM.read_bytes().replace(b"\r\n", b"\n")
        files[guide.DIAGRAM.name] = diagram
        files[guide.SCRIPT.name] = guide.SCRIPT.read_bytes().replace(b"\r\n", b"\n")
        files[guide.PAGE] = guide.render(diagram, standalone=False)
        files["LICENSE.txt"] = (tree / "LICENSE.txt").read_bytes()
        files["AGPL-3.0.txt"] = (ROOT / "AGPL-3.0.txt").read_bytes().replace(b"\r\n", b"\n")
        files["AUTO-MAGIC-NOTICE.txt"] = (
            f"Auto Magic local preview {REVISION}, internal test build.\n"
            f"Based on Automa {VERSION}: https://github.com/AutomaApp/automa/tree/{COMMIT}\n"
            "Modified for offline form previews, scoped permissions, local editor and storage compatibility.\n"
            "The business directory is excluded. See LICENSE.txt and the accompanying source archive.\n"
        ).encode()
        write_zip(target, files)
        for flow in (
            WORKFLOW.name,
            "grouped.automa.json",
            "ads-onboarding.automa.json",
            guide.DIAGRAM.name,
        ):
            (output / flow).write_bytes(files[flow])
        (output / guide.PAGE).write_bytes(guide.render(diagram, standalone=True))
        sources = {}
        for entry in tree.iterdir():
            if entry.name in ("build", "node_modules"):
                continue
            for source in entry.rglob("*") if entry.is_dir() else [entry]:
                if source.is_file():
                    sources[source.relative_to(tree).as_posix()] = source.read_bytes()
        source_suffixes = {".py", ".js", ".json", ".html", ".md", ".patch", ".txt", ".vue"}
        for p in ROOT.rglob("*"):
            if p.is_file() and p.suffix in source_suffixes:
                sources["deploy/automa/" + p.relative_to(ROOT).as_posix()] = p.read_bytes()
        for name in ("__init__.py", "ads_catalog.py"):
            sources["contracts/" + name] = (ROOT.parents[1] / "contracts" / name).read_bytes()
        write_zip(output / f"auto-magic-preview-{REVISION}-source.zip", sources)
    return target


def extract(data: bytes, destination: Path, digest: str, *, native=False):
    from client.workflows.bundle import unpack

    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("扩展 ZIP 校验失败。")
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        config = json.loads(package.read("manifest.json"))
        if native:
            if digest != SHA256:
                raise ValueError("原版只接受锁定的官方包。")
        else:
            if config["name"] != NAME or config["version_name"] != f"{VERSION} / Auto Magic {REVISION}":
                raise ValueError("自部署包版本不匹配。")
            if package.read(WORKFLOW.name) != WORKFLOW.read_bytes():
                raise ValueError("工作流与当前代码版本不匹配。")
        unpack(package, destination)
