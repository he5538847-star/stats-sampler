"""Refresh step: newest-first catalog delta, then pin the inputs for this build."""
import base64, hashlib, json, os, subprocess, sys
from pathlib import Path
import httpx

T, D = os.environ["T"], os.environ["D"]
os.environ.setdefault("MANGA_DATA_TOKEN", T)
H = {"Authorization": "Bearer " + T, "Accept": "application/vnd.github+json"}
API = f"https://api.github.com/repos/{D}"
PTR = "snapshots/jm/LATEST.json"


def raw(path):
    r = httpx.get(f"{API}/contents/{path}", headers=dict(H, Accept="application/vnd.github.raw"), timeout=300, follow_redirects=True)
    return r


def blob(sha):
    r = httpx.get(f"{API}/git/blobs/{sha}", headers=dict(H, Accept="application/vnd.github.raw"), timeout=300, follow_redirects=True)
    r.raise_for_status(); return r.content


def main():
    sys.path.insert(0, os.getcwd())
    r = raw(PTR)
    pin = r.json() if r.status_code == 200 else json.loads(Path("jm_catalog_revision.json").read_text("utf-8"))
    loc = next(l for l in pin["locations"] if l["type"] == "github-blob")
    data = blob(loc["blob"])
    assert hashlib.sha256(data).hexdigest() == pin["sha256"], "pin hash mismatch"
    Path("/tmp/prev.jsonl.gz").write_bytes(data)
    sys.argv = ["x"]
    import importlib.util
    spec = importlib.util.spec_from_file_location("jr", "tools/jm_refresh.py"); jr = importlib.util.module_from_spec(spec); spec.loader.exec_module(jr)
    rep = jr.refresh("/tmp/prev.jsonl.gz", "/tmp/new.jsonl.gz", log=open(os.devnull, "w"))
    if rep["added"]:
        pin = jr.upload("/tmp/new.jsonl.gz", rep)
        body = base64.b64encode(json.dumps(pin, indent=1).encode()).decode()
        cur = httpx.get(f"{API}/contents/{PTR}", headers=H, timeout=60)
        put = dict(message="jm pointer", content=body, **({"sha": cur.json()["sha"]} if cur.status_code == 200 else {}))
        httpx.put(f"{API}/contents/{PTR}", headers=H, json=put, timeout=60).raise_for_status()
        final = Path("/tmp/new.jsonl.gz")
    else:
        final = Path("/tmp/prev.jsonl.gz")
    payload = final.read_bytes()
    Path("seeds").mkdir(exist_ok=True)
    Path("seeds/jm-catalog.jsonl.gz").write_bytes(payload)
    pin = dict(pin, sha256=hashlib.sha256(payload).hexdigest(), size=len(payload),
               locations=[dict(type="repo-path", path="seeds/jm-catalog.jsonl.gz")] + pin["locations"])
    Path("jm_catalog_revision.json").write_text(json.dumps(pin, indent=1), "utf-8")
    out = subprocess.run([sys.executable, "bika_archive_revision.py"], capture_output=True, text=True)
    b = json.loads(out.stdout.strip().splitlines()[-1]) if out.returncode == 0 else {"changed": "skip"}
    print(json.dumps(dict(jm_added=rep["added"], jm_total=rep["albums"], jm_newest_before=rep["newest_before"], bika_changed=b.get("changed"))))


main()
