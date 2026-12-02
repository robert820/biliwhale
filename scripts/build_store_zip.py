"""Build the Chrome Web Store upload zip from an explicit allowlist.

Usage: python scripts/build_store_zip.py [output.zip]
Default output: dist/biliwhale-<version>.zip  (dist/ is git-ignored)

Prints one summary line on success; prints a short error list and exits 1 on failure.
"""
import hashlib, json, pathlib, re, sys, zipfile

ROOT = pathlib.Path(__file__).resolve().parent.parent

# Explicit allowlist (everything else - .git, scripts/, tests/, AI對話/, store-listing/,
# README*, PRIVACY.md, .gitignore, .github/ ... - is never packaged).
ROOT_FILES = {"manifest.json", "popup.html", "LICENSE", "THIRD-PARTY-NOTICES.md"}
ROOT_SUFFIXES = (".js", ".wasm")
ASSET_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".svg")

REQUIRED_MANIFEST = ("manifest_version", "name", "version", "description", "icons", "action", "background")
SENSITIVE = [
    (re.compile(r"[A-Za-z]:\\Users\\", re.I), "local Windows path"),
    (re.compile(r"/(Users|home)/[A-Za-z0-9._-]+/"), "local home path"),
    (re.compile(r"[\w.+-]+@(gmail|outlook|hotmail|yahoo)\.[a-z]+", re.I), "personal email"),
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}"), "GitHub token"),
    (re.compile(r"AIza[0-9A-Za-z_-]{30,}"), "Google API key"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "private key"),
    (re.compile(r"ya29\.[0-9A-Za-z_-]{20,}"), "Google OAuth token"),
]

errors = []


def err(msg):
    errors.append(msg)


def collect():
    files = []
    for p in sorted(ROOT.iterdir()):
        if p.is_file() and (p.name in ROOT_FILES or p.name.endswith(ROOT_SUFFIXES)):
            files.append(p.name)
    assets = ROOT / "assets"
    if assets.is_dir():
        # top level only: sub-folders (e.g. git-ignored design candidates) are never packaged
        for p in sorted(assets.iterdir()):
            if p.is_file() and p.suffix.lower() in ASSET_SUFFIXES:
                files.append(p.relative_to(ROOT).as_posix())
    return files


def check_manifest(files):
    try:
        m = json.loads((ROOT / "manifest.json").read_text(encoding="utf8"))
    except Exception as e:  # noqa: BLE001
        err(f"manifest.json invalid: {e}")
        return None
    for k in REQUIRED_MANIFEST:
        if k not in m:
            err(f"manifest.json missing field: {k}")
    if not re.fullmatch(r"\d+(\.\d+){0,3}", str(m.get("version", ""))):
        err(f"manifest version malformed: {m.get('version')}")
    if m.get("manifest_version") != 3:
        err("manifest_version must be 3")
    refs = list(m.get("icons", {}).values())
    act = m.get("action", {})
    refs += [act.get("default_popup")] + list(act.get("default_icon", {}).values())
    refs.append(m.get("background", {}).get("service_worker"))
    for cs in m.get("content_scripts", []):
        refs += cs.get("js", []) + cs.get("css", [])
    for war in m.get("web_accessible_resources", []):
        for r in war.get("resources", []):
            if "*" not in r:
                refs.append(r)
    fs = set(files)
    for r in filter(None, refs):
        if r.lstrip("/") not in fs:
            err(f"manifest references missing/non-allowlisted file: {r}")
    return m


def i18n_blocks(text):
    """{lang: set(keys)} for the top-level `const I18N = {...}` object (4-space-indented keys)."""
    out = {}
    for lang, body in re.findall(r'^\s{2}"?(zh-TW|zh-CN|en)"?:\s*\{(.*?)^\s{2}\}', text, re.S | re.M):
        out[lang] = set(re.findall(r"^\s{4}(\w+):", body, re.M))
    return out


def check_i18n():
    for name in ("popup.js", "content.js"):
        blocks = i18n_blocks((ROOT / name).read_text(encoding="utf8"))
        if set(blocks) != {"zh-TW", "zh-CN", "en"}:
            err(f"{name}: I18N languages found {sorted(blocks)}")
            continue
        base = blocks["zh-TW"]
        for lang in ("zh-CN", "en"):
            diff = sorted(base ^ blocks[lang])
            if diff:
                err(f"{name}: i18n keys differ zh-TW vs {lang}: {diff[:6]}")


def check_sensitive(files):
    for f in files:
        if f.endswith((".wasm", ".png", ".jpg", ".jpeg", ".webp")):
            continue
        text = (ROOT / f).read_text(encoding="utf8", errors="ignore")
        for rx, what in SENSITIVE:
            m = rx.search(text)
            if m:
                err(f"{f}: {what} found ({m.group(0)[:24]}...)")


def main():
    files = collect()
    if "manifest.json" not in files:
        err("manifest.json not found at repo root")
    manifest = check_manifest(files)
    check_i18n()
    check_sensitive(files)
    if errors:
        print("BUILD FAIL:\n  " + "\n  ".join(errors[:15]))
        return 1
    out = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "dist" / f"biliwhale-{manifest['version']}.zip"
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for f in files:
            z.write(ROOT / f, f)
    with zipfile.ZipFile(out) as z:
        names = z.namelist()
    assert "manifest.json" in names
    print(f"BUILD PASS v{manifest['version']} {len(names)} files {out.stat().st_size} bytes "
          f"sha256={hashlib.sha256(out.read_bytes()).hexdigest()} -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
