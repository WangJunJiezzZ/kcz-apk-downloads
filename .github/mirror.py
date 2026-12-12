"""Mirror a published numeric APK release. Never replace or delete existing assets."""
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

REPO = "WangJunJiezzZ/kcz-apk-downloads"
MIRROR = "GovernzzZ/kcz-apk-downloads"
ROOT = f"/api/v5/repos/{MIRROR}/releases"
CERT = "099af9b7770219d2f0a5cf392b58b8709da92d27b429298d313e67451b741d22"
APK = re.compile(r"(mobile|leanback)-(arm64_v8a|armeabi_v7a|universal)\.apk")
DEST = Path(os.environ.get("RUNNER_TEMP", ".")) / "apk-mirror"


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def api(host, path, token, payload=None, missing_ok=False):
    conn = http.client.HTTPSConnection(host, timeout=30)
    try:
        headers = {"User-Agent": "KCZ-mirror", "Content-Type": "application/json"}
        request_path = path
        if host == "api.atomgit.com":
            request_path += ("&" if "?" in path else "?") + urlencode({"access_token": token})
        else:
            headers["Authorization"] = "Bearer " + token
        body = None if payload is None else json.dumps(payload).encode()
        conn.request("GET" if body is None else "POST", request_path, body, headers)
        resp = conn.getresponse()
        if missing_ok and resp.status == 404:
            return None
        require(resp.status in (200, 201), f"{host} {path} returned HTTP {resp.status}")
        return json.load(resp)
    finally:
        conn.close()


class APKRedirect(HTTPRedirectHandler):
    def __init__(self, allowed):
        self.allowed = allowed

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlsplit(newurl)
        require(parsed.scheme == "https" and parsed.netloc in self.allowed, "Unexpected CDN")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def read_asset(tag, asset, destination=None):
    name = asset["name"]
    mirror = destination is None
    origin = f"atomgit.com/{MIRROR}" if mirror else f"github.com/{REPO}"
    allowed = {"file-cdn.gitcode.com"} if mirror else {
        "release-assets.githubusercontent.com", "objects.githubusercontent.com"}
    web = build_opener(APKRedirect(allowed))
    url = f"https://{origin}/releases/download/{tag}/{name}"
    digest = hashlib.sha256()
    count = 0
    with web.open(Request(url, headers={"Accept-Encoding": "identity"}), timeout=90) as res:
        require(res.status == 200, "Expected full download")
        while chunk := res.read(1024 * 1024):
            count += len(chunk)
            require(count <= asset["size"], "Unexpected size")
            digest.update(chunk)
            if destination is not None:
                destination.write(chunk)
    require(count == asset["size"] and "sha256:" + digest.hexdigest() == asset["digest"],
            "Download digest mismatch: " + name)
    print(origin, name, count, digest.hexdigest(), flush=True)


def validate(tag, asset, tools):
    name = asset["name"]
    mode, abi = APK.fullmatch(name).groups()
    path = DEST / name
    signer = subprocess.check_output([tools / "apksigner", "verify", "--print-certs", path],
                                     text=True)
    fingerprints = {match.lower() for match in re.findall(
        r"^Signer[^\r\n]*? certificate SHA-256 digest:\s*([0-9a-f]{64})\s*$",
        signer, re.M | re.I)}
    require(fingerprints == {CERT},
            "Unexpected APK signing certificate: " + (", ".join(sorted(fingerprints)) or "no fingerprint reported"))
    info = subprocess.check_output([tools / "aapt", "dump", "badging", path], text=True)
    app = "io.github.wangjunjiezzz.tv" + (".mobile" if mode == "mobile" else "")
    require(f"package: name='{app}' versionCode='{tag}'" in info, "Unexpected package/version")
    expected = {"armeabi-v7a", "arm64-v8a"} if abi == "universal" else {abi.replace("_", "-")}
    native = next(line for line in info.splitlines() if line.startswith("native-code:"))
    require(set(re.findall("'([^']+)'", native)) == expected, "Unexpected ABI")


def prepare(tag):
    release = api("api.github.com", f"/repos/{REPO}/releases/tags/{tag}", os.environ["GH_TOKEN"])
    approved_manual = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch" and tag in {"56110", "56111"}
    require(release["tag_name"] == tag and not release["draft"] and (approved_manual or not release["prerelease"]),
            "Expected a published release")
    assets = [a for a in release["assets"] if a["name"].lower().endswith(".apk")]
    require(assets and all(APK.fullmatch(a["name"]) and a["state"] == "uploaded"
                           and 0 < a["size"] <= 2**31 and re.fullmatch("sha256:[0-9a-f]{64}", a.get("digest") or "")
                           for a in assets), "Invalid APK metadata")
    tools = Path(os.environ["ANDROID_HOME"]) / "build-tools"
    sdk = tools / "36.0.0"
    require((sdk / "apksigner").is_file() and (sdk / "aapt").is_file(), "Missing Android Build Tools 36.0.0")
    DEST.mkdir()
    for asset in assets:
        with (DEST / asset["name"]).open("xb") as out:
            read_asset(tag, asset, out)
        validate(tag, asset, sdk)
    (DEST / "manifest.json").write_text(json.dumps(assets))


def put(spec, name):
    url = urlsplit(spec["url"])
    require(url.scheme == "https" and url.netloc in {"file.gitcode.com", "file.atomgit.com", "api.atomgit.com"}
            and url.path.startswith("/") and not url.fragment, "Unrecognized upload URL")
    headers = {k: v for k, v in spec["headers"].items()
               if k.lower().startswith("x-obs-") or k.lower() in ("content-type", "content-md5")}
    path = DEST / name
    headers["Content-Length"] = str(path.stat().st_size)
    conn = http.client.HTTPSConnection(url.hostname, timeout=240)
    try:
        with path.open("rb") as src:
            conn.request("PUT", url.path + "?" + url.query, src, headers)
            response = conn.getresponse()
            require(200 <= response.status < 300, f"Upload failed: HTTP {response.status}")
    finally:
        conn.close()


def sync(tag):
    token = os.environ.get("KCZ_ATOMGIT_TOKEN")
    require(token, "Missing KCZ_ATOMGIT_TOKEN")
    assets = json.loads((DEST / "manifest.json").read_text())
    def atom(path, **kwargs):
        return api("api.atomgit.com", ROOT + path, token, **kwargs)
    def lookup():
        return atom("/tags/" + tag, missing_ok=True)
    release = lookup()
    if release is None:
        notes = "\n\n".join(a["name"] + " " + a["digest"] for a in assets)
        atom("", payload={"tag_name": tag, "target_commitish": "main",
                          "name": "看锤子 Android " + tag, "body": notes})
        release = lookup()
    require(release and release["tag_name"] == tag, "Missing mirror release")
    for asset in assets:
        name = asset["name"]
        require(APK.fullmatch(name), "Unexpected filename")
        if not any(a["name"] == name for a in release.get("assets", [])):
            print("Uploading", name, flush=True)
            spec = atom(f"/{tag}/upload_url?file_name={name}")
            put(spec, name)
        for attempt in range(4):
            try:
                read_asset(tag, asset)
                break
            except (OSError, http.client.HTTPException):
                if attempt == 3:
                    raise
                time.sleep(10 * (attempt + 1))


if __name__ == "__main__":
    try:
        version = os.environ["TAG"]
        require(re.fullmatch("[1-9][0-9]{0,9}", version), "Expected a numeric release tag")
        {"prepare": prepare, "sync": sync}[sys.argv[1]](version)
    except Exception as exc:
        # Network errors may contain signed upload URLs.
        print("Mirror failed:", type(exc).__name__, str(exc) if type(exc) is ValueError else "")
        sys.exit(1)
