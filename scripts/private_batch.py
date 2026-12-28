"""Restore prior inputs, isolate generated files and verify the archive commit."""

from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

SOURCE = Path(".batch-input")
STORE = Path(".batch-destination")
ROOTS = {"tables": Path("outputs"), "reports": Path("case_reports"), "preview": Path("case_reports_preview")}
SUFFIXES = {".xlsx", ".json", ".docx"}


def require(ok):
    if not ok:
        raise ValueError("Batch validation failed")


def numeric(text):
    require(re.fullmatch(r"[1-9][0-9]{0,19}", text))
    return text


def scratch():
    return Path(os.environ["RUNNER_TEMP"])


def hash_file(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def checked_path(root, item):
    require(not item.is_absolute() and ".." not in item.parts and ".git" not in item.parts)
    require(all(not part.startswith(".") for part in item.parts))
    require(item.suffix in SUFFIXES)
    require(not any(ord(c) < 32 for c in str(item)))
    target = root / item
    require(not target.is_symlink() and not root.is_symlink())
    require(target.resolve().is_relative_to(root.resolve()))
    parent = target.parent
    while parent != root:
        require(not parent.is_symlink())
        parent = parent.parent
    return target


def files(root):
    if not root.is_dir():
        return {}
    require(not root.is_symlink())
    out = {}
    for path in sorted(root.rglob("*")):
        require(not path.is_symlink())
        if path.is_file() and path.suffix in SUFFIXES:
            require(0 < path.stat().st_size < 90 * 1024 * 1024)
            out[str(path)] = hash_file(path)
    return out


def restore(target):
    require(SOURCE.is_dir() and not SOURCE.is_symlink())
    for name in dict.fromkeys(("tables", target)):
        root = ROOTS[name]
        for path in files(SOURCE / root):
            item = Path(path).relative_to(SOURCE)
            source = checked_path(SOURCE, item)
            dest = checked_path(Path("."), item)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, dest)
            require(hash_file(dest) == hash_file(source))


def quiet_run(args, phase):
    # Inputs, exception bodies and per-document progress belong to the runner.
    with tempfile.TemporaryFile() as private:
        run = subprocess.run([sys.executable, "-B", *args], stdout=private, stderr=private)
        if run.returncode:
            private.seek(max(0, private.tell() - 65536))
            text = private.read().decode(errors="replace")
            reason = "error"
            for marker, label in (("InsufficientBalance", "credit unavailable"), ("Insufficient Balance", "credit unavailable"),
                                  ("Timeout", "timeout"), ("strict architecture", "quality gate"),
                                  ("validation", "validation"), ("Invalid", "invalid input"),
                                  ("No module named", "dependency"), ("HTTP Error 401", "authentication")):
                if marker in text:
                    reason = label
                    break
            raise RuntimeError(f"{phase} failed ({reason})")
    print(phase + " passed.", flush=True)


def table_args():
    start = os.getenv("START_DATE", "")
    end = os.getenv("END_DATE", "")
    args = ["-m", "mna_weekly_tracker.main", "--days", os.getenv("DAYS", "7"),
            "--output-dir", str(ROOTS["tables"]), "--diagnostic-dir", str(scratch() / "diagnostics"),
            "--write-generated-list", str(scratch() / "generated.txt")]
    if start or end:
        a = datetime.strptime(start, "%Y-%m-%d")
        b = datetime.strptime(end, "%Y-%m-%d")
        require(a.weekday() == 4 and (b - a).days == 7)
        args += ["--start-date", start, "--end-date", end]
        checkpoint = checked_path(SOURCE, Path("inputs") / f"{a:%Y%m%d}T050000_{b:%Y%m%d}T050000.raw.json")
        if checkpoint.exists():
            items = json.loads(checkpoint.read_bytes())
            require(isinstance(items, list) and items and all(isinstance(item, dict) for item in items))
            args += ["--raw-json", str(checkpoint)]
            print("Using the verified original input.", flush=True)
        elif os.environ.get("REQUIRE_CHECKPOINT") == "true":
            raise ValueError("Original input unavailable")
    else:
        require(os.environ.get("REQUIRE_CHECKPOINT") != "true")
        args += ["--recover-missing-weeks", "--recovery-start-date", os.environ["MNA_RECOVERY_START_DATE"]]
    return args


def tables():
    quiet_run(table_args(), "Collection")
    paths = (scratch() / "generated.txt").read_text().splitlines()
    if not paths:
        require(not os.environ.get("START_DATE"))
        print("Coverage already complete.")
        return []
    for value in paths:
        path = Path(value)
        require(path.parent == ROOTS["tables"] and path.suffix == ".xlsx")
        require(checked_path(Path("."), path).is_file())
    receipt = ROOTS["tables"] / "url_validation_latest.json"
    quiet_run(["-m", "mna_weekly_tracker.url_validation", *paths, "--write-json", str(receipt)], "Link validation")
    return paths + [str(receipt)]


def reports(mode, before):
    root = ROOTS[mode]
    require(Path(os.environ["REPORT_OUTPUT_ROOT"]) == root)
    resume = os.environ.get("RESUME_RUN_ID", "")
    if resume:
        where = SOURCE / "pending" / numeric(resume)
        if not where.is_dir():
            where = scratch() / "original-report-recovery"
        require(where.is_dir() and not where.is_symlink())
        os.environ["REPORT_RESUME_ROOT"] = str(where)
    quiet_run(["-m", "mna_case_reports.main"], "Generation")
    progress = [p for p in (root / "_manifests").glob("*_progress.json") if str(p) not in before]
    require(len(progress) == 1)
    result = json.loads(progress[0].read_bytes())
    paths = result["files"]
    require(isinstance(paths, list) and len(set(paths)) == len(paths) == int(os.environ["REPORT_COUNT"]))
    for item in paths:
        p = Path(item)
        require(p.is_relative_to(root) and p.suffix == ".docx")
        require(checked_path(Path("."), p).is_file())
    receipt = root / "_manifests" / ("docx_format_validation_" + numeric(os.environ["GITHUB_RUN_ID"]) + ".json")
    cmd = ["-m", "mna_case_reports.docx_validate", *paths, "--write-json", str(receipt)]
    if os.getenv("REPORT_DOCX_VALIDATE_WARN_ONLY") == "1":
        cmd.append("--warn-only")
    quiet_run(cmd, "Document validation")
    changed = [k for k, v in files(root / "_manifests").items() if before.get(k) != v]
    require(str(progress[0]) in changed and str(receipt) in changed)
    (scratch() / "review.json").write_text(json.dumps([str(progress[0]), str(receipt)]))
    return paths + changed


def stage(mode):
    restore(mode)
    root = ROOTS[mode]
    before = files(root)
    dest = scratch() / "outgoing"
    dest.mkdir()
    run_id = numeric(os.environ["GITHUB_RUN_ID"])
    accepted = False
    try:
        selected = tables() if mode == "tables" else reports(mode, before)
        accepted = True
    finally:
        if not accepted:
            selected = [p for p, h in files(root).items() if before.get(p) != h]
        for path in selected:
            item = Path(path)
            require(item.is_relative_to(root))
            local = checked_path(Path("."), item)
            key = item if accepted else Path("pending") / run_id / item
            target = checked_path(dest, key)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(local, target)
        diag = scratch() / "diagnostics"
        for name in files(diag):
            path = Path(name)
            require(path.suffix == ".json")
            target = checked_path(dest, Path("receipts") / run_id / path.name)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
        if files(dest):
            with open(os.environ["GITHUB_OUTPUT"], "a") as stream:
                stream.write("staged=true\n")


def git(*args, check=True):
    return subprocess.run(["git", "--literal-pathspecs", "-C", str(STORE), *args],
                          capture_output=True, check=check)


def commit():
    outgoing = scratch() / "outgoing"
    bundle = files(outgoing)
    require(bundle and STORE.is_dir() and not STORE.is_symlink())
    require((STORE / ".git").is_dir() and not git("status", "--porcelain").stdout)
    expected = {}
    for name, checksum in bundle.items():
        item = Path(name).relative_to(outgoing)
        require(item.parts[0] in {str(v) for v in ROOTS.values()} | {"pending", "receipts"})
        target = checked_path(STORE, item)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(name, target)
        expected[str(item)] = checksum
    git("add", "--", *sorted(expected))
    if git("diff", "--cached", "--quiet", check=False).returncode:
        git("-c", "user.name=github-actions[bot]", "-c",
            "user.email=41898282+github-actions[bot]@users.noreply.github.com",
            "commit", "-q", "-m", "Archive validated batch or recovery inputs")
    for attempt in range(4):
        pushed = git("push", "-q", "origin", "HEAD:main", check=False)
        for read in range(3):
            if not git("fetch", "-q", "origin", "main", check=False).returncode:
                break
            time.sleep(2 ** read)
        else:
            raise RuntimeError("Archive readback unavailable")
        if all(hashlib.sha256(git("show", "FETCH_HEAD:" + item, check=False).stdout).hexdigest() == sha
               for item, sha in expected.items()):
            print("Archive readback verified.")
            return
        if pushed.returncode == 0:
            raise RuntimeError("Archive content changed after write")
        if attempt < 3:
            git("-c", "user.name=github-actions[bot]", "-c",
                "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                "rebase", "FETCH_HEAD")
            time.sleep(2 ** attempt)
    raise RuntimeError("Archive write failed")


def review(again=False):
    if again:
        progress = os.environ["PROGRESS_MANIFEST"]
        validation = os.getenv("VALIDATION_MANIFEST", "")
    else:
        progress, validation = json.loads((scratch() / "review.json").read_bytes())
    directory = ROOTS["reports"] / "_manifests"
    progress_path = Path(progress)
    require(progress_path.parent == directory and progress_path.name.endswith("_progress.json"))
    require(checked_path(Path("."), progress_path).is_file())
    args = ["scripts/gatex_content_uploader.py", "--source-module", os.environ["GITHUB_REPOSITORY"].split("/")[1],
            "--source-repo", os.environ["GITHUB_REPOSITORY"], "--progress-manifest", progress]
    if validation:
        receipt = Path(validation)
        require(receipt.parent == directory and receipt.name.startswith("docx_format_validation_"))
        require(checked_path(Path("."), receipt).is_file())
        args.extend(["--manifest", validation])
    quiet_run(args, "Private review import")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=(*ROOTS, "commit", "review", "reimport", "restore"))
    command = parser.parse_args().action
    try:
        if command == "commit":
            commit()
        elif command in ("review", "reimport"):
            review(command == "reimport")
        elif command == "restore":
            restore("reports")
        else:
            stage(command)
    except RuntimeError as exc:
        print(f"::error::{exc}")
        return 1
    except Exception as exc:
        print(f"::error::Batch {command} failed ({type(exc).__name__})")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
