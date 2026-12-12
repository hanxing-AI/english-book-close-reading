"""Local-model inventory, evidence-based selection and exact coverage checks."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path, PureWindowsPath
import shutil
import statistics
import subprocess
import sys

LANES = ("translation", "explanation")
RUBRIC = "close-reading-zh-v1"

def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))

def lms_executable():
    exe = Path.home() / ".lmstudio" / "bin" / "lms.exe"
    if exe.is_file():
        return str(exe)
    native = shutil.which("lms")
    if native:
        return native
    if os.environ.get("WSL_DISTRO_NAME") and shutil.which("powershell.exe"):
        profile = subprocess.check_output(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             "[Console]::OutputEncoding = [Text.Encoding]::UTF8; [Environment]::GetFolderPath('UserProfile')"],
            encoding="utf-8", timeout=8).strip()
        windows = subprocess.check_output(
            ["wslpath", "-u", str(PureWindowsPath(profile) / ".lmstudio" / "bin" / "lms.exe")],
            encoding="utf-8", timeout=5).strip()
        if Path(windows).is_file():
            return windows
    raise FileNotFoundError("LM Studio CLI not available")

def lms(*args):
    p = subprocess.run([lms_executable(), *args],
                       check=True, capture_output=True, encoding="utf-8",
                       errors="replace", timeout=20)
    return (p.stdout if "--json" in args else p.stdout + "\n" + p.stderr).strip()

def inventory(estimate=False, context=4096, gpu="0.75"):
    models, loaded = json.loads(lms("ls", "--json")), json.loads(lms("ps", "--json"))
    for m in models:
        m["fingerprint"] = hashlib.sha256(json.dumps(
            [m.get(k) for k in ("modelKey","indexedModelIdentifier","path","sizeBytes","quantization")],
            ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:20]
        if estimate and m.get("type") == "llm":
            try:
                m["estimate"] = lms("load", "--estimate-only", "--context-length",
                                    str(context), "--gpu", gpu, m["modelKey"])
            except (OSError, subprocess.SubprocessError) as e:
                m["estimate_error"] = type(e).__name__
    return {"models": models, "loaded": loaded, "context": context, "gpu": gpu}

def choose(inv, reviews, lane, profile):
    eligible = {m["fingerprint"]: m["modelKey"] for m in inv["models"]
                if m.get("type") == "llm"}
    results = []
    for record in reviews:
        model = eligible.get(record.get("fingerprint"))
        if not model or record.get("lane") != lane or record.get("profile") != profile or record.get("rubric") != RUBRIC:
            continue
        cases = record.get("cases", [])
        ids = [c.get("id") for c in cases]
        if None in ids or len(set(ids)) != len(ids):
            continue
        if sum(c.get("split") == "pilot" for c in cases) < 7 or sum(c.get("split") == "holdout" for c in cases) < 3:
            continue
        ratings = [c.get("quality") for c in cases]
        if any(type(q) is not int or q not in (0, 1, 2) for q in ratings):
            continue
        times = [c.get("total_seconds") for c in cases]
        if any(type(t) not in (int, float) or not math.isfinite(t) or t <= 0 for t in times):
            continue
        if any(c.get("split") not in ("pilot", "holdout") or c.get("critical") is not False for c in cases):
            continue
        quality = sum(ratings) / len(ratings)
        if quality < 1.7 or any(c["quality"] == 0 for c in cases):
            continue
        results.append((statistics.median(times), -quality, model))
    return {"lane": lane, "model": min(results)[2] if results else None,
            "reason": "passed; ranked by median draft plus review/correction time" if results
            else "no qualified local model; evaluate this lane or use the allowed fallback"}

def coverage(source, output):
    """Compare ordered IDs and unchanged English; never use a model for this."""
    if not source:
        raise ValueError("empty source")
    if len({r["id"] for r in source}) != len(source):
        raise ValueError("duplicate source IDs")
    if len(source) != len(output):
        raise ValueError(f"unit count: expected {len(source)}, received {len(output)}")
    for s, o in zip(source, output):
        if s["id"] != o.get("id") or s["en"] != o.get("en"):
            raise ValueError(f"out of order or English changed at {s['id']}")
        if not isinstance(o.get("zh"), str) or not o["zh"].strip():
            raise ValueError(f"missing Chinese at {s['id']}")
    return {"covered_units": len(source)}

def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="command", required=True)
    inv = sub.add_parser("inventory")
    inv.add_argument("--estimate", action="store_true")
    inv.add_argument("--context", type=int, default=4096)
    inv.add_argument("--gpu", default="0.75")
    route = sub.add_parser("route")
    route.add_argument("inventory")
    route.add_argument("reviews")
    route.add_argument("--profile", required=True)
    c = sub.add_parser("check")
    c.add_argument("source")
    c.add_argument("output")
    a = p.parse_args()
    try:
        if a.command == "inventory":
            value = inventory(a.estimate, a.context, a.gpu)
        elif a.command == "route":
            value = [choose(read(a.inventory), read(a.reviews), lane, a.profile) for lane in LANES]
        else:
            value = coverage(read(a.source), read(a.output))
        print(json.dumps(value, ensure_ascii=True, indent=2))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as e:
        print(f"{type(e).__name__}: {e}", file=sys.stderr)
        return 1
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
