"""Make KiSpice-Setup.exe: python installer/windows/build.py [FOLDER]. It needs makensis (NSIS 3)."""

import hashlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PYTHON = "3.13.13"
PYTHON_SHA256 = "8766a8775746235e23cf5aee5027ab1060bb981d93110577adcf3508aa0cbd55"

sys.path.insert(0, str(ROOT / "plugin"))
import build as package  # noqa: E402


def makensis() -> str:
    found = shutil.which("makensis") or next((p for p in (r"C:\Program Files (x86)\NSIS\makensis.exe", r"C:\Program Files\NSIS\makensis.exe") if os.path.isfile(p)), None)
    if not found:
        raise SystemExit("makensis was not found. Install NSIS 3.")
    return found


def main() -> None:
    folder = Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / "dist").resolve()
    folder.mkdir(parents=True, exist_ok=True)
    version, content = package.files()
    with urllib.request.urlopen("https://www.python.org/ftp/python/%s/python-%s-embed-amd64.zip" % (PYTHON, PYTHON), timeout=120) as answer:
        data = answer.read()
    if hashlib.sha256(data).hexdigest() != PYTHON_SHA256:
        raise SystemExit("The Python of python.org has another checksum.")
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp)
        zipfile.ZipFile(io.BytesIO(data)).extractall(stage / "python")
        for name, body in content.items():
            if name.startswith("plugins/"):
                target = stage / "app" / name[len("plugins/"):]
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(body)
        shutil.copy(ROOT / "installer" / "kispice_setup.py", stage)
        out = folder / "KiSpice-Setup.exe"
        subprocess.run([makensis(), "-V3", "-INPUTCHARSET", "UTF8", "-DVERSION=" + version, "-DSTAGE=" + str(stage), "-DOUTFILE=" + str(out), str(HERE / "kispice.nsi")], check=True)
    print("%s: %d bytes" % (out, out.stat().st_size))


if __name__ == "__main__":
    main()
