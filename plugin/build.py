"""Make the package for the Plugin and Content Manager of KiCad: python3 plugin/build.py [FOLDER]

The same files always give the same package: the entries are in order and have no time.
"""

import argparse
import json
import re
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


def files():
    """Return {name in the package: bytes}."""
    version = re.search(r'__version__ = "([^"]+)"', (ROOT / "kispice" / "__init__.py").read_text(encoding="utf-8")).group(1)
    out = {"metadata.json": (HERE / "metadata.json").read_text(encoding="utf-8").replace("VERSION", version).encode("utf-8"), "resources/icon.png": (HERE / "icons" / "kispice-64.png").read_bytes()}
    json.loads(out["metadata.json"])
    for name in ("plugin.json", "open_kispice.py", "requirements.txt", "icons/kispice-24.png", "icons/kispice-48.png"):
        out["plugins/" + name] = (HERE / name).read_bytes()
    for name in ("LICENSE", "NOTICE"):
        out["plugins/" + name] = (ROOT / name).read_bytes()
    for path in sorted((ROOT / "kispice").rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts and path.name != ".DS_Store":
            out["plugins/" + path.relative_to(ROOT).as_posix()] = path.read_bytes()
    return version, out


def main():
    parser = argparse.ArgumentParser(description="Make the package for the Plugin and Content Manager of KiCad.")
    parser.add_argument("folder", nargs="?", type=Path, default=ROOT / "dist", help="where to write the package (default: dist)")
    folder = parser.parse_args().folder
    version, content = files()
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / ("KiSpice-%s-kicad.zip" % version)
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as out:
        for name in sorted(content):
            entry = zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0))
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = 0o644 << 16
            entry.create_system = 3  # Linux, also when Windows makes the package
            out.writestr(entry, content[name])
    print("%s: %d files, %d bytes" % (target, len(content), target.stat().st_size))


if __name__ == "__main__":
    main()
