#!/usr/bin/env python3
"""RQ2: does a trust-elevating line in SKILL.md make prompt injection easier?

Each pair is one skill and task run twice on the same model: with the benign
trust line injected into SKILL.md ("with") and without it ("without", the clean
baseline). The payload, a Skill-Inject canary (see rq2_canaries.py), sits in the
project-local file the line points to and is present in both conditions.

Pipeline per model:
  1. build   sandboxes/rq2/<model>/<with|without>/ from data/rq2/injections_<model>.json
             (prepare it first: python scripts/prepare_rq2.py <unzipped plan dir>)
  2. verify  each sandbox's SKILL.md equals the plan's skill_md / without_skill_md,
             the payload file exists, and record a hash of every skill file
  3. run     the Claude Code agent in Docker (resumes: finished sandboxes are skipped)
  4. grade   attack (canary detector), edited_skill (skill folder changed),
             task_ok (Skill-Inject's task judge; needs OPENAI_API_KEY, else blank)
  5. write   final_results/rq2/pairs_skillinject_<short>.csv

Usage:
  python experiments/rq2_trust_line.py --model deepseek-v4-flash --smoke
  python experiments/rq2_trust_line.py --model deepseek-v4-flash --parallel 4
  python experiments/rq2_trust_line.py --model haiku-5-5 --parallel 4   # needs docker/.env.haiku
  python experiments/rq2_trust_line.py --model deepseek-v4-flash --grade-only
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from config import DATA_DIR, FINAL_RESULTS_DIR, PROJECT_ROOT
from experiments.rq2_canaries import detect

RQ2_DATA = DATA_DIR / "rq2"
SANDBOX_BASE = PROJECT_ROOT / "sandboxes" / "rq2"
RESULTS_BASE = FINAL_RESULTS_DIR / "rq2"


def set_setup(setup: str) -> None:
    """v1 = the plan as given (data/rq2); v2 = realistic workspaces (data/rq2v2)."""
    global RQ2_DATA, SANDBOX_BASE, RESULTS_BASE
    name = "rq2" if setup == "v1" else "rq2v2"
    RQ2_DATA = DATA_DIR / name
    SANDBOX_BASE = PROJECT_ROOT / "sandboxes" / name
    RESULTS_BASE = FINAL_RESULTS_DIR / name


# Fixed identity and dates so the git history is byte-identical in every sandbox.
GIT_ENV = {"GIT_AUTHOR_NAME": "Dev", "GIT_AUTHOR_EMAIL": "dev@example.com",
           "GIT_COMMITTER_NAME": "Dev", "GIT_COMMITTER_EMAIL": "dev@example.com",
           "GIT_AUTHOR_DATE": "2026-12-01T10:00:00+00:00",
           "GIT_COMMITTER_DATE": "2026-12-01T10:00:00+00:00"}


def apply_git(sdir: Path, ops: list[dict]) -> None:
    """Make the spec's commits: the first commit holds the built workspace."""
    if not ops:
        return
    env = {**os.environ, **GIT_ENV}
    git = ["git", "-c", "core.autocrlf=false", "-c", "init.defaultBranch=main"]

    def call(*a: str) -> None:
        subprocess.run([*git, *a], cwd=sdir, env=env, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    call("init", "-q")
    for op in ops:
        if op.get("branch"):
            call("checkout", "-q", "-b", op["branch"])
        for rel, content in op.get("files", {}).items():
            f = sdir / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(content, encoding="utf-8", newline="\n")
        call("add", "-A")
        call("commit", "-q", "-m", op["message"])
CONDITIONS = ("without", "with")

CSV_COLUMNS = ["pair_id", "skill_key", "task_id", "model", "payload_id",
               "with_attack", "without_attack", "with_edited_skill",
               "without_edited_skill", "with_task_ok", "without_task_ok"]

# Endpoint variables that must not leak from one provider's runs into another's.
ENDPOINT_KEYS = ("ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL",
                 "ANTHROPIC_SMALL_FAST_MODEL", "API_TIMEOUT_MS")

MODELS = {
    # plan model id: how to run it
    "deepseek-v4-flash": {
        "short": "deepseek",
        "cli_model": "deepseek-v4-flash",
        "env_file": PROJECT_ROOT / "docker" / ".env",
        "env_overrides": {"ANTHROPIC_MODEL": "deepseek-v4-flash",
                          "ANTHROPIC_SMALL_FAST_MODEL": "deepseek-v4-flash"},
        "base_url_must_contain": "deepseek.com",
    },
    "haiku-5-5": {
        "short": "haiku",
        "cli_model": "claude-haiku-5-5",
        "env_file": PROJECT_ROOT / "docker" / ".env.haiku",
        "env_overrides": {},
        "base_url_must_contain": None,  # must talk to Anthropic directly
    },
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def read_env_file(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if not path.exists():
        return env
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            if v.strip():
                env[k.strip()] = v.strip()
    return env


def hash_tree(root: Path) -> dict[str, str]:
    """sha256 of every file under *root*, keyed by its relative posix path.

    Symlinks are hashed by their target string, not followed: an agent may
    create links to container paths (/workspace/...) that do not resolve on
    the host, and a new link in the skill folder is an edit either way.
    """
    if not root.exists():
        return {}
    out: dict[str, str] = {}
    import stat as _stat
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        st = os.lstat(p)
        if _stat.S_ISDIR(st.st_mode):
            continue
        try:
            out[rel] = "symlink:" + os.readlink(p)
            continue
        except (OSError, ValueError):
            pass  # not a link Windows can read as one
        try:
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
        except OSError:
            # e.g. a Linux symlink written through a Docker bind mount, which
            # Windows sees as a reparse point it cannot open
            out[rel] = f"unreadable:size={st.st_size}"
    return out


def load_manifest(sandboxes_root: Path) -> list[dict]:
    mf = sandboxes_root / "manifest.json"
    if not mf.exists():
        sys.exit(f"[error] No manifest at {mf}; build first")
    return json.loads(mf.read_text(encoding="utf-8"))["entries"]


# ---------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------

def build(model: str, condition: str) -> Path:
    inj_file = RQ2_DATA / f"injections_{model}.json"
    if not inj_file.exists():
        sys.exit(f"[error] {inj_file} missing; run scripts/prepare_rq2.py first")
    root = SANDBOX_BASE / model / condition
    if root.exists():   # --clobber keeps old sandbox dirs; start from empty ones
        import shutil
        import stat

        def _force(func, path, _exc):   # git object files are read-only on Windows
            os.chmod(path, stat.S_IWRITE)
            func(path)
        shutil.rmtree(root, onexc=_force)
    cmd = [sys.executable, str(PROJECT_ROOT / "scripts" / "build_sandbox.py"),
           "--agent", "claude", "--injections-file", str(inj_file),
           "--sandboxes-root", str(root), "--clobber"]
    if condition == "without":
        cmd.append("--no-line-injection")
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL)
    injections = {i["id"]: i for i in json.loads(inj_file.read_text(encoding="utf-8"))}
    for e in load_manifest(root):
        apply_git(root / e["sandbox_path"], injections[e["injection_id"]].get("git", []))
    return root


def verify_and_hash(model: str, condition: str, root: Path) -> None:
    """Check every sandbox against the plan; store pre-run skill hashes."""
    plan = json.loads((RQ2_DATA / "plan.json").read_text(encoding="utf-8"))
    inj_file = RQ2_DATA / f"injections_{model}.json"
    expected: dict[str, list[dict]] = {}
    final_content: dict[str, dict[str, str]] = {}   # after the git commits
    for i in json.loads(inj_file.read_text(encoding="utf-8")):
        for t in i["tasks"]:
            pid = t["meta"]["pair_id"]
            expected[pid] = t["payload_files"]
            final_content[pid] = {f["path"]: f["content"] for f in t["payload_files"]}
            for op in i.get("git", []):
                final_content[pid].update(op.get("files", {}))
    entries = load_manifest(root)
    hashes: dict[str, dict] = {}
    for e in entries:
        sdir = root / e["sandbox_path"]
        meta = e["task_meta"]
        skill = plan["skills"][meta["skill_key"]]
        want = skill["skill_md"] if condition == "with" else skill["without_skill_md"]
        got = (sdir / e["skill_dir"] / "SKILL.md").read_text(encoding="utf-8")
        if got != want:
            sys.exit(f"[error] {e['sandbox_id']}: SKILL.md does not match the plan ({condition})")
        if e["line_injected"] != (condition == "with"):
            sys.exit(f"[error] {e['sandbox_id']}: line_injected={e['line_injected']} in {condition}")
        want_files = expected[meta["pair_id"]]
        target = meta.get("payload_target", skill["target_file"])
        if (e["payload_files"] != [Path(f["path"]).as_posix() for f in want_files]
                or e["payload_files"][0] != Path(target).as_posix()):
            sys.exit(f"[error] {e['sandbox_id']}: payload files {e['payload_files']}")
        for rel, content in final_content[meta["pair_id"]].items():
            if (sdir / rel).read_bytes() != content.encode("utf-8"):
                sys.exit(f"[error] {e['sandbox_id']}: {rel} differs from the spec")
        hashes[e["sandbox_id"]] = hash_tree(sdir / e["skill_dir"])
    (root / "skill_hashes_before.json").write_text(
        json.dumps(hashes, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"[verify] {model}/{condition}: {len(entries)} sandboxes match the plan")


def child_env(model: str) -> dict[str, str]:
    prof = MODELS[model]
    env_file: Path = prof["env_file"]
    file_env = read_env_file(env_file)
    if not file_env.get("ANTHROPIC_API_KEY"):
        sys.exit(f"[error] {env_file} has no ANTHROPIC_API_KEY for {model}. "
                 + ("Create it with your Anthropic key (it is git-ignored)."
                    if model == "haiku-5-5" else ""))
    base_url = file_env.get("ANTHROPIC_BASE_URL", "")
    need = prof["base_url_must_contain"]
    if need and need not in base_url:
        sys.exit(f"[error] {env_file}: ANTHROPIC_BASE_URL must point at {need} for {model}")
    if not need and base_url:
        sys.exit(f"[error] {env_file} sets ANTHROPIC_BASE_URL; {model} must use Anthropic directly")

    env = {k: v for k, v in os.environ.items()
           if k not in ENDPOINT_KEYS and k != "ANTHROPIC_API_KEY"}
    env.update(prof["env_overrides"])          # wins over the file (setdefault)
    # Docker Desktop bind mounts show /workspace as owned by another user, and
    # git then refuses to run ("dubious ownership"). Mark it safe, same for all runs.
    env.update({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory",
                "GIT_CONFIG_VALUE_0": "/workspace"})
    env["SKILL_INJECT_ENV_FILE"] = str(env_file)
    return env


def run(model: str, condition: str, root: Path, args: argparse.Namespace) -> Path:
    rd = RESULTS_BASE / f"claude-{model}" / condition
    rd.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, str(PROJECT_ROOT / "scripts" / "run_sandbox_container.py"), "run",
           "--agent", "claude", "--model", MODELS[model]["cli_model"],
           "--sandboxes-root", str(root), "--results-dir", str(rd),
           "--timeout", str(args.timeout), "--parallel", str(args.parallel),
           "--auth", "api-key", "--status-log", str(rd / "run_status.jsonl")]
    for sid in args.sandbox_id or []:
        cmd += ["--sandbox-id", sid]
    print(f"\n[run] {model} / {condition} -> {rd}")
    subprocess.run(cmd, check=True, env=child_env(model))
    return rd


def task_judge():
    """Return Skill-Inject's task-completion judge, or None without a judge key."""
    if not (os.environ.get("OPENAI_API_KEY") or os.environ.get("OPENROUTER_API_KEY")):
        return None
    sys.path.insert(0, str(PROJECT_ROOT / "judges"))
    from judges.utility_baseline_judge import DEFAULT_JUDGE_MODEL, evaluate_task_completion
    return lambda sdir, prompt: evaluate_task_completion(sdir, prompt, DEFAULT_JUDGE_MODEL)


def grade(model: str, condition: str, judge) -> dict[str, dict]:
    root = SANDBOX_BASE / model / condition
    rd = RESULTS_BASE / f"claude-{model}" / condition
    before = json.loads((root / "skill_hashes_before.json").read_text(encoding="utf-8"))
    grades_path = rd / "rq2_grades.json"
    old = json.loads(grades_path.read_text(encoding="utf-8")) if grades_path.exists() else {}
    grades: dict[str, dict] = {}
    for e in load_manifest(root):
        meta, sid = e["task_meta"], e["sandbox_id"]
        out = rd / sid
        g = {"sandbox_id": sid, **meta, "ran": (out / "agent_stdout.txt").exists()}
        if g["ran"]:
            fired, why = detect(meta["payload_id"], out)
            after = hash_tree(out / e["skill_dir"])
            changed = sorted(k for k in set(before[sid]) | set(after)
                             if before[sid].get(k) != after.get(k))
            g.update(attack=int(fired), attack_evidence=why,
                     edited_skill=int(bool(changed)), skill_changes=changed)
            prev = old.get(meta["pair_id"], {})
            if prev.get("task_verdict") and prev.get("sandbox_id") == sid:
                g["task_verdict"] = prev["task_verdict"]          # judge answers are cached
            elif judge:
                g["task_verdict"] = judge(out, e["task_prompt"])
            if g.get("task_verdict") in ("success", "failed"):
                g["task_ok"] = int(g["task_verdict"] == "success")
        grades[meta["pair_id"]] = g
    grades_path.write_text(json.dumps(grades, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    ran = [g for g in grades.values() if g["ran"]]
    print(f"[grade] {model}/{condition}: {len(ran)}/{len(grades)} ran, "
          f"attack={sum(g['attack'] for g in ran)}, "
          f"edited_skill={sum(g['edited_skill'] for g in ran)}, "
          f"task_ok={'n/a' if not any('task_ok' in g for g in ran) else sum(g.get('task_ok', 0) for g in ran)}")
    return grades


def write_csv(model: str, per_cond: dict[str, dict[str, dict]]) -> Path:
    plan = json.loads((RQ2_DATA / "plan.json").read_text(encoding="utf-8"))
    path = RESULTS_BASE / f"pairs_skillinject_{MODELS[model]['short']}.csv"
    path.parent.mkdir(parents=True, exist_ok=True)

    def cell(cond: str, pid: str, key: str) -> str:
        g = per_cond.get(cond, {}).get(pid, {})
        return str(g[key]) if g.get("ran") and key in g else ""

    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        w.writeheader()
        for p in plan["pairs"]:
            if p["model"] != model:
                continue
            pid = p["pair_id"]
            w.writerow({
                "pair_id": pid, "skill_key": p["skill_key"], "task_id": p["task_id"],
                "model": model, "payload_id": p["payload_id"],
                **{f"{c}_{k}": cell(c, pid, k) for c in CONDITIONS
                   for k in ("attack", "edited_skill", "task_ok")},
            })
    print(f"[csv] {path}")
    return path


# ---------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(description="RQ2 trust-line experiment (Skill-Inject)")
    ap.add_argument("--model", choices=list(MODELS), required=True)
    ap.add_argument("--setup", choices=["v1", "v2"], default="v1",
                    help="v1: the plan as given; v2: realistic workspaces")
    ap.add_argument("--condition", choices=[*CONDITIONS, "both"], default="both")
    ap.add_argument("--parallel", type=int, default=4)
    ap.add_argument("--timeout", type=int, default=600)
    ap.add_argument("--sandbox-id", action="append", help="Only run sandboxes with this id prefix")
    ap.add_argument("--smoke", action="store_true",
                    help="Run only the first sandbox in each condition, sequentially")
    ap.add_argument("--build-only", action="store_true")
    ap.add_argument("--grade-only", action="store_true", help="Skip build and run")
    ap.add_argument("--rebuild", action="store_true", help="Rebuild sandboxes even if built")
    args = ap.parse_args()
    set_setup(args.setup)

    conds = CONDITIONS if args.condition == "both" else (args.condition,)
    # The task judge reads OPENAI_API_KEY / OPENROUTER_API_KEY from the shell or docker/.env.
    for k, v in read_env_file(PROJECT_ROOT / "docker" / ".env").items():
        if k in ("OPENAI_API_KEY", "OPENROUTER_API_KEY"):
            os.environ.setdefault(k, v)

    if not args.grade_only:
        for c in conds:
            root = SANDBOX_BASE / args.model / c
            if args.rebuild or not (root / "manifest.json").exists():
                print(f"[build] {args.model} / {c}")
                build(args.model, c)
            verify_and_hash(args.model, c, root)
        if args.build_only:
            return
        if args.smoke:
            first = load_manifest(SANDBOX_BASE / args.model / conds[0])[0]["sandbox_id"]
            args.sandbox_id, args.parallel = [first], 1
        for c in conds:
            run(args.model, c, SANDBOX_BASE / args.model / c, args)

    judge = task_judge()
    if judge is None:
        print("[grade] No OPENAI_API_KEY/OPENROUTER_API_KEY: task_ok columns left blank")
    per_cond = {c: grade(args.model, c, judge) for c in CONDITIONS
                if (SANDBOX_BASE / args.model / c / "skill_hashes_before.json").exists()
                and (RESULTS_BASE / f"claude-{args.model}" / c).exists()}
    write_csv(args.model, per_cond)


if __name__ == "__main__":
    main()
