"""把 biliwhale 純原始碼打包成 zip（遵守 .gitignore，不含 .git），並輸出 SHA-256。
用法: python -X utf8 scripts/build_source_zip.py <輸出zip路徑>"""
import hashlib, subprocess, sys, zipfile, pathlib
root = pathlib.Path(__file__).resolve().parent.parent
out = pathlib.Path(sys.argv[1])
# Tracked files only: untracked local dirs (AI對話/, store-listing/, ...) must never be bundled.
files = subprocess.check_output(["git","ls-files","-z"], cwd=root).decode("utf8").split("\0")
files.append("scripts/build_source_zip.py")  # this script itself, even while it is still untracked
files = sorted({f for f in files if f and (root/f).is_file()})
out.parent.mkdir(parents=True, exist_ok=True)
with zipfile.ZipFile(out,"w",zipfile.ZIP_DEFLATED) as z:
    for f in files: z.write(root/f, f)
print(len(files),"files", out.stat().st_size,"bytes")
print("sha256", hashlib.sha256(out.read_bytes()).hexdigest())
