"""End-to-end install, use and remove check for KiCad on Linux (CI container)."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
ID = "com.github.hydr0nefn.kispice"
CID = "com_github_hydr0nefn_kispice"
OTHER_PKG = {
    "package": {
        "identifier": "com.example.other",
        "name": "Other Plugin",
    }
}
ALLOWED_PREFIXES = (".cache/pip", ".cache/fontconfig")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _snapshot_tree(root: Path, label: str) -> dict:
    out = {}
    if not root.exists():
        return out
    for dirpath, dirnames, filenames in os.walk(str(root), followlinks=False):
        dirnames.sort()
        filenames.sort()
        base = Path(dirpath)
        for name in dirnames:
            p = base / name
            rel = "%s:%s" % (label, p.relative_to(root).as_posix())
            if os.path.islink(str(p)):
                out[rel] = "LINK:" + os.readlink(str(p))
            else:
                out[rel] = "DIR"
        for name in filenames:
            p = base / name
            rel = "%s:%s" % (label, p.relative_to(root).as_posix())
            if os.path.islink(str(p)):
                out[rel] = "LINK:" + os.readlink(str(p))
            else:
                try:
                    out[rel] = "FILE:" + _sha256(p)
                except OSError as exc:
                    out[rel] = "ERR:" + str(exc)
    return out


def _detect_kicad_version() -> str:
    out = subprocess.run(["kicad-cli", "version"], capture_output=True, text=True, check=True).stdout
    m = re.search(r"(\d+\.\d+)", out)
    if not m:
        raise RuntimeError("Cannot detect KiCad version from: %r" % out)
    return m.group(1)


def _home_has_kispice(home: Path) -> bool:
    for p in (
        home / ".cache" / "kispice",
        *home.glob(".cache/kicad/*/python-environments/" + ID),
        *home.glob(".local/share/kicad/*/3rdparty/plugins/" + CID),
        *home.glob(".local/share/kicad/*/3rdparty/resources/" + CID),
    ):
        if os.path.lexists(str(p)):
            return True
    for ip in home.glob(".config/kicad/*/installed_packages.json"):
        try:
            text = ip.read_text(encoding="utf-8")
            if ID in text:
                return True
        except OSError:
            pass
    return False


def _http_json(url: str, method: str, path: str, body=None, token: str = "") -> tuple:
    parsed = urlsplit(url)
    headers = {"Host": "127.0.0.1:%d" % parsed.port}
    if token:
        headers["X-KiSpice-Token"] = token
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    conn = http.client.HTTPConnection("127.0.0.1", parsed.port, timeout=30)
    try:
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, json.loads(raw.decode("utf-8"))
    finally:
        conn.close()


def _get_page(url: str) -> str:
    parsed = urlsplit(url)
    conn = http.client.HTTPConnection("127.0.0.1", parsed.port, timeout=5)
    try:
        conn.request("GET", parsed.path, headers={"Host": "127.0.0.1:%d" % parsed.port})
        return conn.getresponse().read().decode("utf-8", errors="replace")
    finally:
        conn.close()


def _wait_helper(helper_url: str, timeout: float = 60.0) -> str:
    parsed = urlsplit(helper_url)
    deadline = time.monotonic() + timeout
    last_body = ""
    while time.monotonic() < deadline:
        conn = http.client.HTTPConnection("127.0.0.1", parsed.port, timeout=5)
        try:
            conn.request("GET", parsed.path, headers={"Host": "127.0.0.1:%d" % parsed.port})
            resp = conn.getresponse()
            last_body = resp.read().decode("utf-8", errors="replace")
            if "KiSpice is removed." in last_body or "KiCad stayed open" in last_body:
                break
        except OSError:
            break
        finally:
            conn.close()
        time.sleep(0.3)
    # Wait for helper to linger and remove its own kispice-remove-* folder.
    end = time.monotonic() + 20.0
    tmp = Path(tempfile.gettempdir())
    while time.monotonic() < end:
        if not list(tmp.glob("kispice-remove-*")):
            break
        time.sleep(0.3)
    return last_body


def _is_allowed_diff(key: str, work_dir: Path, plan_stays: set) -> bool:
    if key.startswith("HOME:"):
        rel = key[len("HOME:"):]
        if any(rel == pref or rel.startswith(pref + "/") for pref in ALLOWED_PREFIXES):
            return True
        if rel.endswith(".kicad_prl"):
            return True
        if rel in plan_stays:
            return True
        # Parent dirs created inside allowed prefixes or work dirs
        return False
    if key.startswith("TMP:"):
        rel = key[len("TMP:"):]
        if rel.endswith(".kicad_prl"):
            return True
        if rel in plan_stays:
            return True
        # Ignore our temporary build/project working dir and fontconfig/pip temp files
        wname = work_dir.name
        if rel == wname or rel.startswith(wname + "/"):
            return True
    return False


def main() -> int:
    if os.environ.get("KISPICE_REMOVE_CHECK") != "1":
        print("Refusing to run: set KISPICE_REMOVE_CHECK=1.", file=sys.stderr)
        return 2

    home = Path.home()
    if _home_has_kispice(home):
        print("Refusing to run: HOME already contains KiSpice.", file=sys.stderr)
        return 2

    ver = _detect_kicad_version()
    cfg_dir = home / ".config" / "kicad" / ver
    cfg_dir.mkdir(parents=True, exist_ok=True)
    ip_path = cfg_dir / "installed_packages.json"
    kc_path = cfg_dir / "kicad_common.json"

    initial_ip = json.dumps({"packages": [OTHER_PKG]}, indent=4, sort_keys=True, ensure_ascii=False) + "\n"
    initial_kc = json.dumps({"system": {"working_dir": ""}}, indent=4, sort_keys=True, ensure_ascii=False) + "\n"
    with open(str(ip_path), "w", encoding="utf-8", newline="") as out:
        out.write(initial_ip)
    with open(str(kc_path), "w", encoding="utf-8", newline="") as out:
        out.write(initial_kc)
    tmp_root = Path(tempfile.gettempdir())
    work = Path(tempfile.mkdtemp(prefix="remove-check-"))
    fake_kicad = None
    try:
        # A user has used KiCad before: it writes its own settings files at the first start.
        sample = ROOT / "examples" / "sensor-board"
        subprocess.run(["kicad-cli", "sch", "export", "netlist", "-o", str(work / "first.xml"), str(sample / "sensor-board.kicad_sch")], check=True, cwd=str(work), capture_output=True)
        subprocess.run(["kicad-cli", "pcb", "export", "pos", "-o", str(work / "first.pos"), str(sample / "sensor-board.kicad_pcb")], check=True, cwd=str(work), capture_output=True)
        ip_bytes_before = ip_path.read_bytes()
        kc_before = json.loads(kc_path.read_text(encoding="utf-8"))
        snap1 = {}
        snap1.update(_snapshot_tree(home, "HOME"))
        snap1.update(_snapshot_tree(tmp_root, "TMP"))

        # Build plugin zip and unpack like PCM.
        build_dir = work / "build"
        subprocess.run([sys.executable, str(ROOT / "plugin" / "build.py"), str(build_dir)], check=True)
        zip_path = next(build_dir.glob("KiSpice-*-kicad.zip"))

        thirdparty = home / ".local" / "share" / "kicad" / ver / "3rdparty"
        plugin_dir = thirdparty / "plugins" / CID
        resources_dir = thirdparty / "resources" / CID
        plugin_dir.mkdir(parents=True, exist_ok=True)
        resources_dir.mkdir(parents=True, exist_ok=True)

        with zipfile.ZipFile(str(zip_path)) as zf:
            metadata = json.loads(zf.read("metadata.json").decode("utf-8"))
            for info in zf.infolist():
                if info.is_dir():
                    continue
                if info.filename.startswith("plugins/"):
                    dest = plugin_dir / info.filename[len("plugins/"):]
                elif info.filename.startswith("resources/"):
                    dest = resources_dir / info.filename[len("resources/"):]
                else:
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(zf.read(info.filename))

        # Add entry to installed_packages.json as PCM does.
        ip_data = {"packages": [OTHER_PKG, {"package": metadata}]}
        with open(str(ip_path), "w", encoding="utf-8", newline="") as out:
            out.write(json.dumps(ip_data, indent=4, sort_keys=True, ensure_ascii=False) + "\n")

        # Create venv at KiCad's python-environments/ID and install plugin/requirements.txt.
        env_dir = home / ".cache" / "kicad" / ver / "python-environments" / ID
        env_dir.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run([sys.executable, "-m", "venv", "--system-site-packages", str(env_dir)], check=True)
        vpy = env_dir / "bin" / "python"
        subprocess.run([str(vpy), "-m", "pip", "install", "-q", "-r", str(plugin_dir / "requirements.txt")], check=True)

        # Copy example project into work dir and exercise KiSpice from the plugin environment.
        proj = work / "sensor-board"
        shutil.copytree(str(ROOT / "examples" / "sensor-board"), str(proj))
        env = dict(os.environ, PYTHONPATH=str(plugin_dir))

        for args in (
            ["doctor"],
            ["op", str(proj)],
            ["run", str(proj), "--tran", "10m"],
            ["check", str(proj)],
        ):
            done = subprocess.run([str(vpy), "-m", "kispice"] + args, cwd=str(proj), env=env, capture_output=True, text=True)
            if done.returncode not in (0, 3):
                raise RuntimeError("kispice %s failed (%d):\n%s\n%s" % (" ".join(args), done.returncode, done.stdout, done.stderr))

        # Start server with open --no-browser, make one request, save bench, then POST /api/remove.
        proc = subprocess.Popen(
            [str(vpy), "-m", "kispice", "open", str(proj), "--no-browser", "--no-link"],
            cwd=str(proj),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        server_url = ""
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline:
            line = proc.stdout.readline()
            if not line and proc.poll() is not None:
                raise RuntimeError("kispice open exited early with code %d" % proc.returncode)
            m = re.search(r"http://127\.0\.0\.1:\d+/\?token=\S+", line)
            if m:
                server_url = m.group(0)
                break
        if not server_url:
            proc.kill()
            raise RuntimeError("Did not get server URL from kispice open.")

        token = parse_qs(urlsplit(server_url).query)["token"][0]
        status, state = _http_json(server_url, "GET", "/api/state", token=token)
        if status != 200:
            raise RuntimeError("/api/state returned %d" % status)
        status, _ = _http_json(server_url, "PUT", "/api/bench", body={"bench": state["bench"], "rev": state["rev"]}, token=token)
        if status != 200:
            raise RuntimeError("PUT /api/bench returned %d" % status)
        status, plan = _http_json(server_url, "GET", "/api/remove", token=token)
        if status != 200:
            raise RuntimeError("GET /api/remove returned %d" % status)

        stays_keys = set()
        for st in plan.get("stays", []):
            p = Path(st["path"])
            if home in p.parents:
                stays_keys.add(p.relative_to(home).as_posix())
            if tmp_root in p.parents:
                stays_keys.add(p.relative_to(tmp_root).as_posix())

        # KiCad is open: nothing goes before the user closes it.
        shutil.copy(shutil.which("sleep"), str(work / "kicad"))
        fake_kicad = subprocess.Popen([str(work / "kicad"), "600"])
        status, rm_resp = _http_json(server_url, "POST", "/api/remove", body={"delete": []}, token=token)
        if status != 200 or "url" not in rm_resp:
            raise RuntimeError("POST /api/remove returned %d: %r" % (status, rm_resp))

        proc.wait(timeout=15)
        time.sleep(12.0)
        body = _get_page(rm_resp["url"])
        if "Close KiCad" not in body or not plugin_dir.is_dir() or not env_dir.is_dir() or not (home / ".cache" / "kispice").is_dir():
            print("With KiCad open, the helper must wait and delete nothing:\n%s" % body, file=sys.stderr)
            return 1
        fake_kicad.kill()
        fake_kicad.wait()
        body = _wait_helper(rm_resp["url"], timeout=60.0)
        if "KiSpice is removed." not in body:
            print("Helper final page:\n%s" % body, file=sys.stderr)
            return 1

        # Verify byte equality of installed_packages.json and kicad_common.json.
        errors = []
        if ip_path.read_bytes() != ip_bytes_before:
            errors.append("installed_packages.json differs from initial snapshot")
        # kicad-cli writes its current folder there. This must be a folder of the user, never one of ours.
        kc_after = json.loads(kc_path.read_text(encoding="utf-8"))
        folder = kc_after["system"].pop("working_dir", "")
        kc_before["system"].pop("working_dir", "")
        if kc_after != kc_before or CID in folder or ID in folder:
            errors.append("kicad_common.json differs: working_dir=%r" % folder)

        snap2 = {}
        snap2.update(_snapshot_tree(home, "HOME"))
        snap2.update(_snapshot_tree(tmp_root, "TMP"))

        for key in sorted(set(snap1.keys()) | set(snap2.keys())):
            if snap1.get(key) == snap2.get(key) or key == "HOME:" + kc_path.relative_to(home).as_posix():
                continue
            if _is_allowed_diff(key, work, stays_keys):
                continue
            errors.append("%s: %r -> %r" % (key, snap1.get(key), snap2.get(key)))

        if errors:
            for e in errors:
                print("DIFF: " + e, file=sys.stderr)
            return 1
        print("OK: install, use, remove left no unexpected differences.")
        return 0
    finally:
        if fake_kicad is not None:
            fake_kicad.kill()
        shutil.rmtree(str(work), ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
