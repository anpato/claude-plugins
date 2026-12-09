#!/usr/bin/env python3
"""devx: facts for the devx agent (developer experience and platform engineering).

Each subcommand gathers evidence; the agent interprets it. Nothing here changes a repo.

  env       workspace layer, stack, toolchain pins, env-file keys, stale deps, docker
  ports     TCP listeners with the repo each one runs from
  ai        agent setup of a repo: instructions, agents, skills, hooks, MCP, per-repo plugins
  friction  where agent sessions in this repo lose time: signals (friction bursts, retry loops, slow
            steps, cold cache, polling, context limits), what each hook costs, waits by tool and command
  bench     time a workflow and keep a ledger; --compare against the baseline
  ci        GitHub Actions duration, failure and rerun rates per workflow (read-only)
  check    cheap subset for the SessionStart hook (--hook), silent when the repo is clean

Stdlib only. Text output by default, --json for machine use.
"""
import argparse
import functools
import hashlib
import json
import os
import platform
import re
import shlex
import socket
import statistics
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

HOME = Path.home()
CLAUDE_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR") or HOME / ".claude")
STATE_DIR = Path(os.environ.get("DEVX_STATE_DIR") or HOME / ".local" / "state" / "devx")

PRUNE = {
    "node_modules", ".git", "dist", "build", "venv", ".venv", "target", "vendor", ".turbo",
    ".next", "coverage", "__pycache__", ".cache", "lib", "out", ".terraform",
}

# Per-repo plugins and shared skills each stack should have, per
# ~/.claude/rules/skills-and-plugins.md: language plugins are off globally and on per repo.
# Add new stack mappings here.
STACK_SETUP = {
    "typescript": {"plugins": ["typescript-lsp"], "skills": []},
    "python": {"plugins": ["pyright-lsp"], "skills": []},
    "go": {"plugins": ["gopls-lsp"], "skills": []},
    "rust": {"plugins": ["rust-analyzer-lsp"], "skills": []},
}
LANGUAGE_PLUGINS = {p for s in STACK_SETUP.values() for p in s["plugins"]}

FAILED_CONCLUSIONS = {"failure", "timed_out", "startup_failure"}
CI_MAX_RUN_S = 6 * 3600
# Tools that wait on a person by design: their time and rejections aren't friction.
HUMAN_TOOLS = {"AskUserQuestion", "ExitPlanMode", "EnterPlanMode"}

# friction signals, from the DX observability system's definitions; tune here.
SIGNALS = {
    "burst_blocks": 3, "burst_window_s": 300,      # friction burst: guard blocks close together
    "retry_failures": 3, "retry_window_s": 600,    # retry loop: the transcript version of a crash loop
    "slow_step_s": 60,                             # slow step: an inner-loop call over this
    "cold_cache_pct": 30,                          # cold cache: turbo hit rate under this
    "marathon_s": 7200,                            # marathon session
    "smooth_edits": 20,                            # smooth session: this many edits, no blocks
}
# Workflow tags that sit in the edit → feedback loop; a slow one of these is a slow step.
INNER_TAGS = {"unit tests", "typecheck", "lint", "build", "install", "git commit", "git push", "e2e"}


# ---------------------------------------------------------------- helpers

def run(cmd, cwd=None, timeout=10):
    """Run argv; return (rc, stdout, stderr). rc 127 when the program is missing."""
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except FileNotFoundError:
        return 127, "", f"{cmd[0]}: not found"
    except subprocess.TimeoutExpired:
        return 124, "", f"{cmd[0]}: timed out after {timeout}s"


def pct(values, q):
    if not values:
        return None
    v = sorted(values)
    return v[min(len(v) - 1, int(round(q * (len(v) - 1))))]


def parse_ts(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def fmt_s(v):
    if v is None:
        return "-"
    if v >= 3600:
        return f"{v / 3600:.1f}h"
    if v >= 60:
        return f"{v / 60:.1f}m"
    return f"{v:.1f}s"


def table(rows, headers):
    if not rows:
        return "  (none)"
    cols = [headers] + [[str(c) for c in r] for r in rows]
    widths = [max(len(r[i]) for r in cols) for i in range(len(headers))]
    out = []
    for n, r in enumerate(cols):
        out.append("  " + "  ".join(c.ljust(widths[i]) if i == 0 else c.rjust(widths[i])
                                    for i, c in enumerate(r)))
        if n == 0:
            out.append("  " + "  ".join("-" * w for w in widths))
    return "\n".join(out)


def emit(data, as_json, render):
    if as_json:
        print(json.dumps(data, indent=2, default=str))
    else:
        print(render(data))


def git_root(path):
    """Nearest ancestor holding .git (dir or worktree file), without a subprocess."""
    p = Path(path).resolve()
    for d in [p] + list(p.parents):
        if (d / ".git").exists():
            return d
    return None


def main_checkout(root):
    """The primary checkout of a repo, given any of its worktrees."""
    rc, out, _ = run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=root)
    if rc == 0 and out.strip():
        common = Path(out.strip())
        if common.name == ".git":
            return common.parent
    return Path(root)


def worktrees(root):
    rc, out, _ = run(["git", "worktree", "list", "--porcelain"], cwd=root)
    paths = []
    if rc == 0:
        for line in out.splitlines():
            if line.startswith("worktree "):
                paths.append(Path(line[9:]))
    return paths or [Path(root)]


def github_slug(root):
    rc, out, _ = run(["git", "remote", "get-url", "origin"], cwd=root)
    if rc != 0:
        return None
    m = re.search(r"[:/]([^/:]+)/([^/]+?)(?:\.git)?/?$", out.strip())
    return f"{m.group(1)}/{m.group(2)}" if m else None


def repo_key(root):
    main = main_checkout(root)
    h = hashlib.sha1(str(main).encode()).hexdigest()[:8]
    return f"{main.name}-{h}"


def state_path(root, name):
    d = STATE_DIR / repo_key(root)
    d.mkdir(parents=True, exist_ok=True)
    return d / name


def load_json(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def resolve_root(arg):
    start = Path(arg or os.getcwd()).expanduser()
    return git_root(start) or start.resolve()


# ---------------------------------------------------------------- workspace layer

def is_layer(d):
    return (d / "repos.json").is_file() and (d / "scripts" / "doctor.sh").is_file()


def find_layer(root):
    """A workspace layer (a *-base repo: repos.json + scripts/doctor.sh) that governs root."""
    root = Path(root)
    if is_layer(root):
        return {"path": str(root), "self": True}
    seen = set()
    for base in (root, main_checkout(root)):
        parent = base.parent
        if parent in seen or not parent.is_dir():
            continue
        seen.add(parent)
        try:
            siblings = sorted(p for p in parent.iterdir() if p.is_dir())
        except OSError:
            continue
        for sib in siblings:
            if not is_layer(sib):
                continue
            manifest = load_json(sib / "repos.json") or {}
            names = {r.get("name") for r in manifest.get("repos", []) if isinstance(r, dict)}
            if main_checkout(root).name in names or root.name in names:
                return {"path": str(sib), "self": False, "lists_repo": True}
    return None


def layer_services(layer_path):
    manifest = load_json(Path(layer_path) / "repos.json") or {}
    ports = {}
    for s in manifest.get("services", []):
        if isinstance(s, dict) and s.get("port"):
            ports[int(s["port"])] = f"{Path(layer_path).name}:{s.get('name')} ({s.get('repo', '?')})"
    emu = manifest.get("emulators", {})
    for port in emu.get("emulatorPorts", []) or []:
        ports.setdefault(int(port), f"{Path(layer_path).name}:emulators (docker)")
    return ports


# ---------------------------------------------------------------- env

def read_text(p, limit=200_000):
    try:
        with open(p, "r", errors="replace") as f:
            return f.read(limit)
    except OSError:
        return ""


def walk(root, max_depth=3):
    root = Path(root)
    for dirpath, dirnames, filenames in os.walk(root):
        depth = len(Path(dirpath).relative_to(root).parts)
        dirnames[:] = [d for d in dirnames if d not in PRUNE and not (depth >= max_depth)]
        yield Path(dirpath), filenames


def detect_stack(root):
    root = Path(root)
    s = {"stacks": [], "files": [], "scripts": {}, "make_targets": []}

    def has(name):
        return (root / name).exists()

    pkg = load_json(root / "package.json") if has("package.json") else None
    if pkg is not None:
        s["stacks"].append("node")
        s["files"].append("package.json")
        s["scripts"] = {k: v for k, v in (pkg.get("scripts") or {}).items()}
        if pkg.get("workspaces"):
            s["node_workspaces"] = True
        for lock, mgr in (("package-lock.json", "npm"), ("pnpm-lock.yaml", "pnpm"),
                          ("yarn.lock", "yarn"), ("bun.lockb", "bun"), ("bun.lock", "bun")):
            if has(lock):
                s["package_manager"] = mgr
                s["lockfile"] = lock
                break
        if has("tsconfig.json") or has("tsconfig.base.json"):
            s["stacks"].append("typescript")
    if has("go.mod"):
        s["stacks"].append("go")
    if has("Cargo.toml"):
        s["stacks"].append("rust")
    if any(has(f) for f in ("pyproject.toml", "requirements.txt", "setup.py", "Pipfile", "uv.lock")):
        s["stacks"].append("python")
    for f in ("Makefile", "justfile", "Taskfile.yml", "compose.yml", "compose.yaml",
              "docker-compose.yml", "docker-compose.yaml", "Dockerfile", "firebase.json",
              "conductor.json", "Brewfile", ".tool-versions", "mise.toml", ".nvmrc",
              ".node-version", ".python-version", "rust-toolchain", "rust-toolchain.toml",
              "repos.json", ".devcontainer"):
        if has(f):
            s["files"].append(f)
    if has("Makefile"):
        targets = re.findall(r"^([A-Za-z0-9][A-Za-z0-9_.-]*):(?!=)", read_text(root / "Makefile"), re.M)
        s["make_targets"] = sorted(set(targets))
    if list(root.glob("*.tf")) or list(root.glob("infra*/**/*.tf")):
        s["stacks"].append("terraform")
    return s


def version_tuple(text):
    m = re.search(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?", text or "")
    return tuple(int(x) for x in m.groups() if x is not None) if m else None


def toolchains(root, stack):
    root = Path(root)
    out = []

    def add(tool, pin, source, active, compare_len, newer_ok=False):
        pt, at = version_tuple(pin), version_tuple(active)
        if pt is None:
            return
        status = "unknown"
        if at is not None:
            n = min(compare_len, len(pt))
            if newer_ok:
                status = "ok" if at[:n] >= pt[:n] else "mismatch"
            else:
                status = "ok" if at[:n] == pt[:n] else "mismatch"
        else:
            status = "missing"
        out.append({"tool": tool, "pinned": pin.strip(), "source": source,
                    "active": (active or "").strip() or None, "status": status})

    node_pin = None
    for f in (".nvmrc", ".node-version"):
        if (root / f).is_file():
            node_pin = (read_text(root / f).strip().splitlines() or [""])[0], f
            break
    if node_pin and version_tuple(node_pin[0]):
        rc, v, _ = run(["node", "-v"], timeout=5)
        pin = node_pin[0]
        # "22" pins the major; "22.11.0" pins exactly
        add("node", pin, node_pin[1], v if rc == 0 else None, len(version_tuple(pin)))
    if "go" in stack["stacks"]:
        m = re.search(r"^go\s+(\S+)", read_text(root / "go.mod"), re.M)
        if m:
            rc, v, _ = run(["go", "env", "GOVERSION"], timeout=5)
            add("go", m.group(1), "go.mod", v if rc == 0 else None, 2, newer_ok=True)
    if (root / ".python-version").is_file():
        pin = read_text(root / ".python-version").strip().splitlines()[0]
        rc, v, err = run(["python3", "--version"], timeout=5)
        add("python", pin, ".python-version", (v or err) if rc == 0 else None, 2)
    return out


ENV_EXAMPLES = (".env.example", ".env.sample", ".env.template", ".env.dist")
ENV_KEY = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")


def env_keys(path):
    return {m.group(1) for line in read_text(path).splitlines() if (m := ENV_KEY.match(line))}


def env_files(root):
    """Compare each .env.example with its .env by key name. Values are never read out."""
    res = []
    for d, files in walk(root, 3):
        for ex in ENV_EXAMPLES:
            if ex not in files:
                continue
            target = d / ".env"
            rel = str((d / ex).relative_to(root))
            if not target.exists():
                res.append({"example": rel, "env": None, "missing_keys": sorted(env_keys(d / ex))})
                continue
            missing = sorted(env_keys(d / ex) - env_keys(target))
            res.append({"example": rel, "env": str(target.relative_to(root)), "missing_keys": missing})
    return res


def stale_deps(root, stack):
    root = Path(root)
    res = []

    def check(lock, marker, fix):
        lp, mp = root / lock, root / marker
        if not lp.exists():
            return
        if not mp.exists():
            res.append({"lockfile": lock, "installed": None, "fix": fix, "status": "not installed"})
        elif lp.stat().st_mtime > mp.stat().st_mtime + 1:
            res.append({"lockfile": lock, "installed": marker, "fix": fix,
                        "status": "lockfile newer than install"})

    check("package-lock.json", "node_modules/.package-lock.json", "npm ci")
    check("pnpm-lock.yaml", "node_modules/.modules.yaml", "pnpm install --frozen-lockfile")
    check("yarn.lock", "node_modules/.yarn-state.yml", "yarn install --immutable")
    check("uv.lock", ".venv/pyvenv.cfg", "uv sync")
    return res


def docker_state():
    rc, out, err = run(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=6)
    if rc == 127:
        return {"installed": False}
    ctx_rc, ctx, _ = run(["docker", "context", "show"], timeout=3)
    return {"installed": True, "running": rc == 0, "server": out.strip() or None,
            "context": ctx.strip() if ctx_rc == 0 else None,
            "error": None if rc == 0 else (err.strip().splitlines() or [""])[-1][:200]}


def cmd_env(args):
    root = resolve_root(args.repo)
    stack = detect_stack(root)
    layer = find_layer(root)
    data = {
        "repo": str(root),
        "main_checkout": str(main_checkout(root)),
        "layer": layer,
        "stack": stack,
        "toolchains": toolchains(root, stack),
        "env_files": env_files(root),
        "stale_deps": stale_deps(root, stack),
        "docker": docker_state() if not args.no_docker else None,
        "instructions": [f for f in ("CLAUDE.md", "AGENTS.md", "README.md", "CONTRIBUTING.md")
                         if (root / f).is_file()],
        "scope": {"layer": REPO, "stack": REPO, "toolchain_pins": REPO, "toolchain_active": ENGINEER,
                  "env_files": ENGINEER, "stale_deps": ENGINEER, "docker": ENGINEER},
    }
    if layer:
        lp = Path(layer["path"])
        data["layer_entrypoints"] = [str(p.relative_to(lp)) for p in
                                     sorted((lp / "scripts").glob("*.sh"))
                                     if p.name in ("doctor.sh", "setup.sh", "dev.sh", "stack.sh")]

    def render(d):
        L = [f"repo: {d['repo']}"]
        if d["main_checkout"] != d["repo"]:
            L.append(f"worktree of: {d['main_checkout']}")
        if d["layer"]:
            who = "this repo is" if d["layer"]["self"] else f"governed by {d['layer']['path']}"
            L.append(f"workspace layer: {who} — use its scripts "
                     f"({', '.join(d.get('layer_entrypoints') or [])}) before hand-rolled commands")
        else:
            L.append("workspace layer: none found")
        s = d["stack"]
        L.append(f"stack: {', '.join(s['stacks']) or '-'}"
                 + (f" ({s.get('package_manager')})" if s.get("package_manager") else ""))
        L.append(f"files: {', '.join(s['files']) or '-'}")
        if s["scripts"]:
            L.append(f"package scripts ({len(s['scripts'])}): {', '.join(list(s['scripts'])[:25])}"
                     + (" …" if len(s["scripts"]) > 25 else ""))
        if s["make_targets"]:
            L.append(f"make targets: {', '.join(s['make_targets'][:25])}")
        L.append("toolchains (the pin is the repo's; a mismatch with what's active is your setup):")
        L.append(table([[t["tool"], t["pinned"], t["source"], t["active"] or "-", t["status"]]
                        for t in d["toolchains"]], ["tool", "pinned", "from", "active", "status"]))
        bad_env = [e for e in d["env_files"] if e["env"] is None or e["missing_keys"]]
        L.append(f"env files [your setup]: {len(d['env_files'])} example(s), {len(bad_env)} with gaps in your local "
                 f".env files (key names only)")
        for e in bad_env:
            what = "no .env" if e["env"] is None else f"missing {len(e['missing_keys'])}"
            L.append(f"  {e['example']}: {what}: {', '.join(e['missing_keys'][:12])}"
                     + (" …" if len(e["missing_keys"]) > 12 else ""))
        for sd in d["stale_deps"]:
            L.append(f"deps [your setup]: {sd['lockfile']}: {sd['status']} (fix: {sd['fix']})")
        dk = d["docker"]
        if dk is not None:
            if not dk["installed"]:
                L.append("docker [your setup]: not installed")
            else:
                L.append(f"docker [your setup]: {'running' if dk['running'] else 'not running'}"
                         + (f", context {dk['context']}" if dk.get("context") else "")
                         + (f" ({dk['error']})" if dk.get("error") else ""))
        L.append(f"instructions: {', '.join(d['instructions']) or 'none'}")
        return "\n".join(L)

    emit(data, args.json, render)


# ---------------------------------------------------------------- ports

def parse_lsof_listen(text):
    """Parse `lsof -nP -iTCP -sTCP:LISTEN -F pcn` into [{pid, command, addr, port}]."""
    res, pid, command = [], None, None
    seen = set()
    for line in text.splitlines():
        if not line:
            continue
        tag, val = line[0], line[1:]
        if tag == "p":
            pid, command = int(val), None
        elif tag == "c":
            command = val
        elif tag == "n" and pid is not None:
            m = re.match(r"^(.*):(\d+)$", val)
            if not m:
                continue
            addr, port = m.group(1), int(m.group(2))
            if (pid, port) in seen:
                continue
            seen.add((pid, port))
            res.append({"pid": pid, "command": command, "addr": addr, "port": port})
    return res


def parse_lsof_cwd(text):
    cwds, pid = {}, None
    for line in text.splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("n") and pid is not None:
            cwds[pid] = line[1:]
    return cwds


TEMP_DIRS = ("/var/folders/", "/private/var/folders/", "/tmp/", "/private/tmp/")


def parse_ps(text):
    """`ps -o pid=,ppid=,comm=` → {pid: (ppid, executable)}."""
    out = {}
    for line in text.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            out[int(parts[0])] = (int(parts[1]), parts[2].strip())
    return out


def orphan_reason(cwd, ppid, exe):
    """Why a listener looks left behind, or None. A directory that's gone, or a binary built into a temp dir
    (go test, go run) whose parent has exited: launchd (pid 1) adopted it, so nothing will stop it."""
    if cwd and (any(t in cwd for t in (".orca-trash", "/.Trash/", "(deleted)")) or not Path(cwd).exists()):
        return "runs from a deleted or trashed directory"
    if ppid == 1 and exe and exe.startswith(TEMP_DIRS):
        return "its parent exited (a test or go run binary)"
    return None


def cmd_ports(args):
    rc, out, err = run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-F", "pcn"], timeout=15)
    if rc not in (0, 1):
        print(f"lsof failed: {err.strip()}", file=sys.stderr)
        sys.exit(1)
    listeners = parse_lsof_listen(out)
    if args.port:
        listeners = [entry for entry in listeners if entry["port"] in args.port]
    pids = sorted({entry["pid"] for entry in listeners})
    cwds, procs = {}, {}
    if pids:
        _, cout, _ = run(["lsof", "-a", "-p", ",".join(map(str, pids)), "-d", "cwd", "-F", "pn"], timeout=15)
        cwds = parse_lsof_cwd(cout)
        _, pout, _ = run(["ps", "-o", "pid=,ppid=,comm=", "-p", ",".join(map(str, pids))], timeout=15)
        procs = parse_ps(pout)
    root = resolve_root(args.repo) if args.repo else git_root(os.getcwd())
    expected = {}
    layer = find_layer(root) if root else None
    if layer:
        expected = layer_services(layer["path"])
    for entry in listeners:
        cwd = cwds.get(entry["pid"])
        entry["cwd"] = cwd
        r = git_root(cwd) if cwd and cwd != "/" else None
        entry["repo"] = str(main_checkout(r)) if r else None
        entry["worktree"] = str(r) if r and r != Path(entry["repo"]) else None
        entry["expected"] = expected.get(entry["port"])
        ppid, exe = procs.get(entry["pid"], (None, None))
        entry["orphan_reason"] = orphan_reason(cwd, ppid, exe)
        entry["orphan"] = bool(entry["orphan_reason"])
    listeners.sort(key=lambda e: e["port"])
    data = {"listeners": listeners, "layer": layer}

    def render(d):
        rows = []
        for e in d["listeners"]:
            where = e["worktree"] or e["repo"] or e["cwd"] or "?"
            where = where.replace(str(HOME), "~")
            rows.append([e["port"], e["addr"], e["pid"], (e["command"] or "?")[:18],
                         ("ORPHAN " if e["orphan"] else "") + where, e["expected"] or ""])
        head = ("TCP listeners [your setup] (cwd → repo; 'expected' is from the workspace layer's repos.json; "
                "ORPHAN = runs from a deleted or trashed directory, or a test binary whose parent exited)\n")
        return head + table(rows, ["port", "addr", "pid", "command", "runs from", "expected"])

    emit(data, args.json, render)


# ---------------------------------------------------------------- ai

FRONTMATTER = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.S)


def frontmatter(path):
    m = FRONTMATTER.match(read_text(path, 20_000))
    if not m:
        return None
    fields = {}
    for line in m.group(1).splitlines():
        mm = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
        if mm:
            fields[mm.group(1)] = mm.group(2).strip()
    return fields


def enabled_plugins(*settings_files):
    on, off = set(), set()
    for f in settings_files:
        d = load_json(f) or {}
        for k, v in (d.get("enabledPlugins") or {}).items():
            name = k.split("@")[0]
            (on if v else off).add(name)
            if v:
                off.discard(name)
            else:
                on.discard(name)
    return on


def instruction_refs(path):
    """@imports and relative markdown links in an instruction file that don't resolve."""
    text = read_text(path)
    base = Path(path).parent
    broken = []
    in_code = False
    for n, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        for m in re.finditer(r"(?:^|\s)@((?:~|\.{1,2})?/?[A-Za-z0-9_.\-/]+\.[A-Za-z0-9]+)", line):
            ref = m.group(1)
            p = Path(ref).expanduser() if ref.startswith("~") else base / ref
            if not p.exists():
                broken.append({"line": n, "ref": "@" + ref})
        for m in re.finditer(r"\]\(([^)\s]+)\)", line):
            ref = m.group(1).split("#")[0]
            if not ref or re.match(r"^[a-z]+:", ref) or ref.startswith("/"):
                continue
            if not (base / ref).exists():
                broken.append({"line": n, "ref": ref})
    return broken


def home_refs(path):
    """Backticked ~/ paths in global instructions that don't exist."""
    broken = []
    for n, line in enumerate(read_text(path).splitlines(), 1):
        for m in re.finditer(r"`(~/[^`\s*<>]+)`", line):
            ref = m.group(1).rstrip(".,:;)")
            if not Path(ref).expanduser().exists():
                broken.append({"line": n, "ref": ref})
    return broken


def hook_audit(root):
    """Hook scripts nobody wires, and wired hook commands that point at missing files."""
    cdir = root / ".claude"
    settings = [cdir / "settings.json", cdir / "settings.local.json"]
    blob = "\n".join(read_text(s) for s in settings)
    unwired, missing = [], []
    hdir = cdir / "hooks"
    if hdir.is_dir():
        for f in sorted(hdir.iterdir()):
            if not f.is_file() or f.name.startswith(("test_", ".")) or f.suffix in (".md", ".txt", ".json"):
                continue
            if re.search(r"(_test|\.test)\.", f.name):
                continue
            if f.name not in blob:
                unwired.append(str(f.relative_to(root)))
    for s in settings:
        d = load_json(s) or {}
        for event, groups in (d.get("hooks") or {}).items():
            for g in groups or []:
                for h in g.get("hooks", []):
                    cmd = h.get("command", "")
                    for m in re.finditer(r"(?:\$\{?CLAUDE_PROJECT_DIR\}?\"?/|(?<![\w/~$]))(\.claude/[^\s\"';|&)]+)", cmd):
                        rel = m.group(1)
                        if "*" in rel:
                            continue
                        if not (root / rel).exists() and f'[ -f "$CLAUDE_PROJECT_DIR/{rel}" ]' not in cmd:
                            missing.append({"settings": s.name, "event": event, "path": rel})
    return unwired, missing


REPO, ENGINEER = "repo", "engineer"
SCOPE_LABEL = {REPO: "Repo: shared, everyone who clones it hits this",
               ENGINEER: "Your setup: this engineer only (personal config, machine, local state)"}


def tracked_files(root):
    """Paths git tracks under the agent-config locations: committed config is the repo's, the rest is personal."""
    rc, out, _ = run(["git", "ls-files", "--", ".claude", "CLAUDE.md", "AGENTS.md", "CLAUDE.local.md", ".mcp.json",
                      ".husky"], cwd=root, timeout=5)
    return set(out.splitlines()) if rc == 0 else None


def ai_audit(root, include_global=True):
    root = Path(root)
    cdir = root / ".claude"
    res = {"repo": str(root), "findings": [], "inventory": {}}
    F = res["findings"]
    tracked = tracked_files(root)

    def scope_of(rel):
        """Committed → repo; untracked or ignored → the engineer's. Without git, judge by name."""
        rel = rel.split(":")[0]
        if tracked is None:
            return ENGINEER if rel.endswith((".local.json", ".local.md")) else REPO
        return REPO if rel in tracked else ENGINEER

    def finding(kind, severity, detail, where, fix=None, scope=REPO):
        F.append({"kind": kind, "severity": severity, "detail": detail, "where": where, "fix": fix, "scope": scope})

    instr = {}
    for name in ("CLAUDE.md", "AGENTS.md", "CLAUDE.local.md", ".claude/CLAUDE.md"):
        p = root / name
        if p.is_file():
            lines = read_text(p).count("\n") + 1
            instr[name] = lines
            for b in instruction_refs(p):
                finding("broken-reference", "warn", f"{b['ref']} does not resolve", f"{name}:{b['line']}",
                        "fix or remove the reference", scope_of(name))
    res["inventory"]["instructions"] = instr
    if not instr:
        finding("no-instructions", "warn", "no CLAUDE.md or AGENTS.md", str(root),
                "add a short CLAUDE.md: how to run, test and verify; the repo's rules")
    elif "CLAUDE.md" not in instr and "AGENTS.md" in instr:
        finding("agents-md-only", "info", "AGENTS.md without CLAUDE.md: Claude Code reads CLAUDE.md",
                "AGENTS.md", "add a CLAUDE.md containing '@AGENTS.md'")
    for name, lines in instr.items():
        if lines > 400:
            finding("large-instructions", "info", f"{lines} lines loaded every session", name,
                    "move task-specific detail into skills, path-scoped rules or docs")

    for kind, pattern in (("agent", "agents/*.md"), ("skill", "skills/*/SKILL.md"), ("command", "commands/*.md")):
        files = sorted(cdir.glob(pattern)) if cdir.is_dir() else []
        res["inventory"][kind + "s"] = len(files)
        if kind == "command":
            continue
        for f in files:
            fm = frontmatter(f)
            rel = str(f.relative_to(root))
            if fm is None:
                finding(f"{kind}-no-frontmatter", "warn", "no YAML frontmatter, so Claude Code won't load it",
                        rel, "add ---/name/description/--- or delete it", scope_of(rel))
            elif (kind == "agent" and not fm.get("name")) or not fm.get("description"):
                finding(f"{kind}-incomplete-frontmatter", "warn",
                        "frontmatter lacks name or description", rel, "add the missing field", scope_of(rel))

    unwired, missing = hook_audit(root)
    for u in unwired:
        finding("hook-unwired", "warn", "hook script is referenced by no settings file", u,
                "wire it in .claude/settings.json or delete it", scope_of(u))
    for m in missing:
        where = f".claude/{m['settings']}"
        finding("hook-missing-script", "fail", f"{m['event']} hook runs {m['path']}, which doesn't exist",
                where, "restore the script or remove the hook", scope_of(where))

    global_settings = CLAUDE_DIR / "settings.json"
    repo_settings = [cdir / "settings.json", cdir / "settings.local.json"]
    global_on = enabled_plugins(global_settings)
    repo_on = enabled_plugins(*repo_settings)
    effective = enabled_plugins(global_settings, *repo_settings)
    res["inventory"]["plugins_repo"] = sorted(repo_on)

    mcp = load_json(root / ".mcp.json") or {}
    servers = sorted((mcp.get("mcpServers") or {}).keys())
    res["inventory"]["mcp_servers"] = servers

    def norm(s):
        return re.sub(r"[-_](mcp|lsp)$|^mcp[-_]", "", s.lower())

    for s in servers:
        dup = [p for p in effective if norm(p) == norm(s)]
        if dup:
            finding("mcp-duplicate", "warn", f".mcp.json server '{s}' duplicates the '{dup[0]}' plugin",
                    ".mcp.json", "drop one; two copies of the same tools cost context and confuse tool choice",
                    scope_of(".mcp.json"))

    stack = detect_stack(root)
    for st in stack["stacks"]:
        want = STACK_SETUP.get(st)
        if not want:
            continue
        for plug in want["plugins"]:
            if plug not in effective:
                finding("repo-setup-missing", "warn", f"{st} repo without the {plug} plugin", ".claude/settings.local.json",
                        f"set enabledPlugins['{plug}@claude-plugins-official']=true in .claude/settings.local.json",
                        ENGINEER)
        for skill in want["skills"]:
            if not (cdir / "skills" / skill).exists():
                finding("repo-setup-missing", "warn", f"{st} repo without the {skill} skill", ".claude/skills/",
                        f"ln -s ~/.agents/skills/{skill} .claude/skills/{skill} and add it to .git/info/exclude",
                        ENGINEER)

    if include_global:
        for plug in sorted(global_on & LANGUAGE_PLUGINS):
            finding("global-language-plugin", "info", f"{plug} is enabled globally; the skills-and-plugins rule "
                    "puts language plugins per repo", str(global_settings).replace(str(HOME), "~"),
                    "turn it off globally and on in the repos of that stack", ENGINEER)
        for f in [CLAUDE_DIR / "CLAUDE.md"] + sorted((CLAUDE_DIR / "rules").glob("*.md")):
            for b in home_refs(f):
                finding("broken-reference", "warn", f"{b['ref']} does not exist",
                        f"{str(f).replace(str(HOME), '~')}:{b['line']}", "create it or fix the reference", ENGINEER)
    return res


def cmd_ai(args):
    root = resolve_root(args.repo)
    data = ai_audit(root, include_global=not args.no_global)

    def render(d):
        inv = d["inventory"]
        L = [f"repo: {d['repo']}",
             "instructions: " + (", ".join(f"{k} ({v} lines)" for k, v in inv.get("instructions", {}).items()) or "none"),
             f"agents: {inv.get('agents', 0)}  skills: {inv.get('skills', 0)}  commands: {inv.get('commands', 0)}  "
             f"mcp servers: {', '.join(inv.get('mcp_servers') or []) or '-'}  "
             f"repo plugins: {', '.join(inv.get('plugins_repo') or []) or '-'}",
             ""]
        order = {"fail": 0, "warn": 1, "info": 2}
        if not d["findings"]:
            L.append("no findings")
        for scope in (REPO, ENGINEER):
            rows = sorted((f for f in d["findings"] if f["scope"] == scope), key=lambda f: (order[f["severity"]], f["kind"]))
            if not rows:
                continue
            L.append(f"{SCOPE_LABEL[scope]}:")
            for f in rows:
                L.append(f"  [{f['severity']}] {f['kind']}: {f['where']}: {f['detail']}")
                if f.get("fix"):
                    L.append(f"      fix: {f['fix']}")
            L.append("")
        return "\n".join(L).rstrip()

    emit(data, args.json, render)


# ---------------------------------------------------------------- friction

TAGS = [
    ("git commit", re.compile(r"\bgit\s+(?:-c\s+\S+\s+)*commit\b")),
    ("git push", re.compile(r"\bgit\s+push\b")),
    ("git fetch/pull", re.compile(r"\bgit\s+(?:fetch|pull)\b")),
    ("typecheck", re.compile(r"\b(?:tsc|tsgo|typecheck)\b")),
    ("lint", re.compile(r"\b(?:eslint|lint|go vet)\b")),
    ("unit tests", re.compile(r"\b(?:jest|vitest|pytest|go test|cargo test|npm (?:run )?test)\b")),
    ("e2e", re.compile(r"\b(?:playwright|e2e)\b")),
    ("install", re.compile(r"\b(?:npm (?:ci|install|i)|pnpm install|yarn install|pip install|uv sync|go mod download)\b")),
    ("build", re.compile(r"\b(?:npm run build|go build|cargo build|docker build|make build|vite build)\b")),
    ("docker", re.compile(r"\bdocker\b")),
    ("nvm", re.compile(r"(?:\bnvm\s+use\b|nvm\.sh)")),
    ("polling", re.compile(r"\bsleep\s+\d")),
    ("network", re.compile(r"\b(?:curl|wget)\b")),
    ("gh", re.compile(r"\bgh\s+")),
]

PREFIX = re.compile(
    r"^\s*(?:\(\s*)?(?:"
    r"cd\s+(?:\"[^\"]*\"|'[^']*'|\S+)\s*(?:&&|;)\s*"
    r"|(?:source|\.)\s+\S*nvm\.sh\S*\s*(?:[^&;]*)(?:&&|;)\s*"
    r"|nvm\s+use\b[^&;]*(?:&&|;)\s*"
    r"|export\s+[A-Za-z_][A-Za-z0-9_]*=\S*\s*(?:&&|;)\s*"
    r"|[A-Za-z_][A-Za-z0-9_]*=(?:\$\((?:[^()]|\([^()]*\))*\)|\"[^\"]*\"|'[^']*'|\S*)\s*(?:&&|;)?\s*"
    r"|timeout\s+\d+[smh]?\s+"
    r"|(?:/usr/bin/)?time\s+(?:-p\s+)?"
    r"|set\s+-[a-z]+\s*(?:&&|;)\s*"
    r")+"
)
DEEP = {"npm": 2, "pnpm": 2, "yarn": 2, "npx": 1, "git": 1, "docker": 1, "kubectl": 1, "go": 1,
        "cargo": 1, "make": 1, "terraform": 1, "gcloud": 2, "gh": 2, "firebase": 1, "uv": 1,
        "pip": 1, "orca": 2, "brew": 1, "bun": 2}


# A compound command counts under its heaviest step, heaviest first: `gofmt && go vet && go test` waits on the
# tests, not on gofmt. With none of these, the first step is the family.
WEIGHT = ["e2e", "unit tests", "build", "install", "typecheck", "lint", "git push", "git commit"]


def steps(command):
    """Split on top-level &&, || and ; (not inside quotes or $(...)). A pipe stays one step: its later stages
    filter the first. Text from a heredoc on is one step, so a here-document's body is never read as commands."""
    head, sep, body = command.partition("<<")
    out, cur, quote, depth, i = [], [], None, 0, 0
    while i < len(head):
        c = head[i]
        if quote:
            quote = None if c == quote else quote
        elif c in "'\"":
            quote = c
        elif head.startswith("$(", i):
            depth += 1
        elif c == ")" and depth:
            depth -= 1
        elif not depth and (head.startswith("&&", i) or head.startswith("||", i) or c == ";"):
            out.append("".join(cur))
            cur = []
            i += 1 if c == ";" else 2
            continue
        cur.append(c)
        i += 1
    out.append("".join(cur) + sep + body)
    return [x for x in (o.strip() for o in out) if x]


def heaviest(parts):
    def rank(part):
        tags = tags_for(part)
        return min((WEIGHT.index(t) for t in tags if t in WEIGHT), default=len(WEIGHT))
    return min(parts, key=rank)  # min keeps the first of equals


def strip_prefix(command):
    """The command without the setup in front of it (cd, env vars, nvm, timeout, time)."""
    first = re.sub(r"\s*\n\s*", " ; ", command.strip())[:400]
    prev = None
    while prev != first:
        prev = first
        first = PREFIX.sub("", first)
        first = re.sub(r"^\s*(?:&&|\|\||;)\s*", "", first)
    return first


def family(command):
    """A stable, privacy-safe key for a shell command: program + subcommand, no arguments."""
    first = strip_prefix(command)
    if re.match(r"^\s*(for|while|until)\b", first):
        return "loop (for/while)"
    if re.match(r"^\s*cat\s*>", first) or re.match(r"^\s*cat\s+<<", first):
        return "write file (heredoc)"
    parts = steps(first)
    if len(parts) > 1:
        return family(heaviest(parts))
    try:
        toks = shlex.split(first, posix=True)
    except ValueError:
        toks = first.split()
    if not toks:
        return "?"
    prog = toks[0]
    if "/" in prog:
        parts = prog.split("/")
        prog = "/".join(parts[-2:]) if parts[-2:-1] == ["scripts"] else parts[-1]
    if prog in ("python", "python3", "node") and len(toks) > 1 and toks[1] in ("-", "-c", "-e"):
        return f"{prog} (inline)"
    if prog in ("bash", "sh", "zsh") and len(toks) > 1 and toks[1] == "-c":
        return f"{prog} -c"
    depth = DEEP.get(prog, 1 if prog.endswith(".sh") else 0)
    if prog in ("npm", "pnpm", "yarn", "bun"):
        sub_cmd = next((t for j, t in enumerate(toks[1:], 1) if not t.startswith("-")
                        and toks[j - 1] not in ("--prefix", "-w", "--workspace", "-C", "--dir")), None)
        if sub_cmd not in ("run", "exec", "run-script"):
            depth = 1
    key = [prog]
    rest = toks[1:]
    i = 0
    while i < len(rest) and len(key) <= depth:
        t = rest[i]
        if prog in ("npm", "pnpm", "yarn") and t in ("--prefix", "-w", "--workspace", "-C", "--dir"):
            i += 2
            continue
        if t.startswith("-") or "/" in t or "=" in t or t in ("&&", "|", ";"):
            break
        key.append(t)
        i += 1
    return " ".join(key)[:48]


def tags_for(command):
    return [name for name, rx in TAGS if rx.search(command)]


def transcript_files(root, days):
    """Transcripts whose session ran in this repo or one of its worktrees."""
    projects = CLAUDE_DIR / "projects"
    if not projects.is_dir():
        return [], {}
    main = main_checkout(root)
    paths = {Path(root).resolve(), main.resolve()} | {p.resolve() for p in worktrees(root)}
    name = main.name

    def enc(p):
        return re.sub(r"[^A-Za-z0-9]", "-", str(p))

    encs = {enc(p) for p in paths}
    cutoff = time.time() - days * 86400
    files, scope = [], {"by_worktree_path": 0, "by_repo_name": 0}
    for d in projects.iterdir():
        if not d.is_dir():
            continue
        hit = None
        if any(d.name == e or d.name.startswith(e + "-") for e in encs):
            hit = "by_worktree_path"
        elif re.search(rf"-{re.escape(enc(name))}(-|$)", d.name):
            hit = "by_repo_name"
        if not hit:
            continue
        for f in d.rglob("*.jsonl"):
            try:
                if f.stat().st_mtime >= cutoff:
                    files.append(f)
                    scope[hit] += 1
            except OSError:
                pass
    return files, scope


def iter_records(path):
    needles = ('"tool_use"', '"tool_result"', "toolDenialKind", '"hook_', '"compact_boundary"')
    try:
        with open(path, "r", errors="replace") as f:
            for line in f:
                if not any(n in line for n in needles):
                    continue
                try:
                    yield json.loads(line)
                except ValueError:
                    continue
    except OSError:
        return


ERROR_CLASSES = [
    ("tool misuse", re.compile(r"has not been read yet|modified since read|does not exist on \{|InputValidationError|"
                               r"Input validation error|File does not exist|String to replace not found|old_string|"
                               r"not unique|Invalid tool parameters|No such tool", re.I)),
    ("hook blocked", re.compile(r"(PreToolUse|PostToolUse|UserPromptSubmit)\S* hook error|blocked by hook", re.I)),
    ("browser tooling", re.compile(r"browser is already running|No page found|Execution context was destroyed|"
                                   r"Emulating viewport|locator\.|browserBackend|strict mode violation", re.I)),
    ("denied", re.compile(r"doesn't want to proceed|denied|not allowed|rejected", re.I)),
    ("timeout", re.compile(r"timed? ?out|Timeout\w*Error|Timeout \d+ms", re.I)),
    ("command failed", re.compile(r"^Exit code \d+|exit status|command not found", re.I)),
]

EDIT_TOOLS = {"Edit", "MultiEdit", "Write", "NotebookEdit"}
HOOK_KINDS = {"hook_success", "hook_blocking_error", "hook_cancelled"}
TURBO_CACHED = re.compile(r"Cached:\s+(\d+) cached, (\d+) total")
HOOK_SCRIPT_EXT = (".sh", ".py", ".ts", ".js", ".cjs", ".mjs", ".rb")


def error_class(text):
    for name, rx in ERROR_CLASSES:
        if rx.search(text or ""):
            return name
    return "other"


def result_text(block):
    c = block.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return " ".join(x.get("text", "") for x in c if isinstance(x, dict))
    return ""


@functools.lru_cache(maxsize=256)
def hook_key(command):
    """Name a hook by the script it runs, or by its command family. Never by its output.

    Hooks can be long inline scripts and the same few run thousands of times: split on separators (linear,
    no regex backtracking) and cache per command."""
    names = [t.rsplit("/", 1)[-1] for t in re.split(r"[\s\"'(){};|&=`]+", command or "")]
    scripts = [n for n in names if n.endswith(HOOK_SCRIPT_EXT) and len(n) > 3]
    return scripts[-1] if scripts else (family(command) if command else "?")


def bursts(times, n, window):
    """Non-overlapping runs of n events within window seconds."""
    times = sorted(times)
    count, i = 0, 0
    while i + n <= len(times):
        if times[i + n - 1] - times[i] <= window:
            count += 1
            i += n
        else:
            i += 1
    return count


def friction(files, since_ts):
    rows = []
    denials = {}
    human_waits = 0
    sess = {}
    hooks = {}
    caches = []

    def session(sid):
        return sess.setdefault(sid, {"first": None, "last": None, "edits": 0, "blocks": {}, "fails": {},
                                     "misuse": 0, "auto_compactions": 0})

    for path in files:
        pending = {}
        for d in iter_records(path):
            ts = parse_ts(d.get("timestamp"))
            if ts is None or ts < since_ts:
                continue
            s = session(d.get("sessionId"))
            s["first"] = ts if s["first"] is None else min(s["first"], ts)
            s["last"] = ts if s["last"] is None else max(s["last"], ts)
            t = d.get("type")
            if t == "attachment":
                a = d.get("attachment") or {}
                kind = a.get("type")
                if kind not in HOOK_KINDS:
                    continue
                cmd = a.get("command") or (a.get("blockingError") or {}).get("command") or ""
                key = (a.get("hookName") or a.get("hookEvent") or "?", hook_key(cmd))
                h = hooks.setdefault(key, {"durs": [], "runs": 0, "blocks": 0, "cancelled": 0})
                h["runs"] += 1
                if isinstance(a.get("durationMs"), (int, float)):
                    h["durs"].append(a["durationMs"] / 1000)
                if kind == "hook_blocking_error":
                    h["blocks"] += 1
                    s["blocks"][a.get("toolUseID") or f"hook@{ts}"] = (ts, f"hook {key[0]} {key[1]}")
                elif kind == "hook_cancelled":
                    h["cancelled"] += 1
                continue
            if t == "system":
                if d.get("subtype") == "compact_boundary" and (d.get("compactMetadata") or {}).get("trigger") == "auto":
                    s["auto_compactions"] += 1
                continue
            msg = d.get("message") or {}
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            if t == "assistant":
                for b in content:
                    if b.get("type") == "tool_use":
                        inp = b.get("input") or {}
                        pending[b.get("id")] = (b.get("name"), inp, ts)
            elif t == "user":
                pdec = d.get("permissionDecision") or {}
                for b in content:
                    if b.get("type") != "tool_result" or b.get("tool_use_id") not in pending:
                        continue
                    tid = b["tool_use_id"]
                    tool, inp, t0 = pending.pop(tid)
                    what = family(inp.get("command", "")) if tool == "Bash" else tool
                    text = result_text(b)
                    if tool in EDIT_TOOLS:
                        s["edits"] += 1
                    if b.get("is_error"):
                        cls = error_class(text)
                        if cls == "tool misuse":
                            s["misuse"] += 1
                        elif cls == "hook blocked":
                            s["blocks"].setdefault(tid, (ts, f"hook on {what}"))
                    if tool in HUMAN_TOOLS:
                        continue
                    kind = d.get("toolDenialKind")
                    if kind or pdec.get("decision") == "reject":
                        k = (kind or pdec.get("source") or "reject", what)
                        denials[k] = denials.get(k, 0) + 1
                        if kind:  # an automatic guard said no; a person's own rejection is steering, not friction
                            s["blocks"].setdefault(tid, (ts, f"denied {what}"))
                        continue
                    if str(pdec.get("source", "")).startswith("user"):
                        human_waits += 1
                        continue
                    if tool == "Bash" and inp.get("run_in_background"):
                        continue
                    dur = ts - t0
                    if dur < 0:
                        continue
                    limit = (inp.get("timeout") or 120000) / 1000 if tool == "Bash" else 3600
                    clamped = dur > limit + 5
                    dur = min(dur, limit)
                    tur = d.get("toolUseResult") if isinstance(d.get("toolUseResult"), dict) else {}
                    row = {
                        "tool": tool, "dur": dur, "clamped": clamped, "ts": t0, "sid": d.get("sessionId"),
                        "error": bool(b.get("is_error")),
                        "timeout": bool(tur.get("timedOutAfterMs")) or bool(tur.get("interrupted")),
                    }
                    if tool == "Bash":
                        cmd = inp.get("command", "")
                        row["family"] = what
                        row["tags"] = tags_for(cmd)
                        if row["error"]:
                            s["fails"].setdefault(what, []).append(t0)
                        m = TURBO_CACHED.search(text)
                        if m and int(m.group(2)):
                            caches.append(100 * int(m.group(1)) / int(m.group(2)))
                    rows.append(row)
    sess.pop(None, None)
    data = summarize_friction(rows, denials, human_waits, len(sess))
    data["signals"] = signals(sess, rows, caches, data["tags"])
    data["hooks"] = hook_costs(hooks)
    return data


def hook_costs(hooks):
    out = []
    for (name, script), h in hooks.items():
        out.append({"hook": name, "script": script, "n": h["runs"], "total_s": round(sum(h["durs"]), 1),
                    "p90_s": round(pct(h["durs"], .9) or 0, 1), "blocks": h["blocks"], "cancelled": h["cancelled"]})
    out.sort(key=lambda o: (-o["total_s"], -o["blocks"]))
    return out


def signals(sess, rows, caches, tags):
    """Andre's DX observability signals, adapted to what transcripts show. Thresholds live in SIGNALS."""
    S = SIGNALS

    def top(counter):
        if not counter:
            return ""
        k, v = max(counter.items(), key=lambda x: x[1])
        return f"{k} ({v})"

    out = []
    burst_n, burst_sessions, burst_causes = 0, 0, {}
    retry_n, retry_sessions, retry_fams = 0, 0, {}
    for s in sess.values():
        blocks = list(s["blocks"].values())
        b = bursts([t for t, _ in blocks], S["burst_blocks"], S["burst_window_s"])
        if b:
            burst_n += b
            burst_sessions += 1
            for _, cause in blocks:
                burst_causes[cause] = burst_causes.get(cause, 0) + 1
        hit = False
        for fam, times in s["fails"].items():
            r = bursts(times, S["retry_failures"], S["retry_window_s"])
            if r:
                retry_n += r
                hit = True
                retry_fams[fam] = retry_fams.get(fam, 0) + r
        retry_sessions += hit
    out.append({"signal": "friction burst", "count": burst_n, "sessions": burst_sessions,
                "detail": top(burst_causes),
                "rule": f"{S['burst_blocks']}+ hook blocks or automatic denials within {S['burst_window_s'] // 60} min"})
    out.append({"signal": "retry loop", "count": retry_n, "sessions": retry_sessions, "detail": top(retry_fams),
                "rule": f"one command family fails {S['retry_failures']}+ times within {S['retry_window_s'] // 60} min"})

    slow = {}
    slow_sessions = set()
    for r in rows:
        if r["tool"] == "Bash" and r["dur"] > S["slow_step_s"]:
            for t in r["tags"]:
                if t in INNER_TAGS:
                    slow[t] = slow.get(t, 0) + 1
                    slow_sessions.add(r["sid"])
    out.append({"signal": "slow step", "count": sum(slow.values()), "sessions": len(slow_sessions),
                "detail": ", ".join(f"{k} {v}" for k, v in sorted(slow.items(), key=lambda x: -x[1])),
                "rule": f"a foreground {'/'.join(sorted(INNER_TAGS))} call over {S['slow_step_s']} s"})

    cold = [c for c in caches if c < S["cold_cache_pct"]]
    out.append({"signal": "cold cache", "count": len(cold), "sessions": None,
                "detail": f"of {len(caches)} turbo runs" if caches else "no turbo output seen",
                "rule": f"turbo cache hit rate under {S['cold_cache_pct']}%"})

    poll = next((t for t in tags if t["tag"] == "polling"), None)
    out.append({"signal": "polling", "count": poll["n"] if poll else 0,
                "sessions": len({r["sid"] for r in rows if r["tool"] == "Bash" and "polling" in r["tags"]}),
                "detail": f"{fmt_s(poll['total_s'])} waiting" if poll else "",
                "rule": "calls that sleep, alone or in a loop: a readiness check would replace them"})

    ctx = [s for s in sess.values() if s["auto_compactions"]]
    out.append({"signal": "context limit", "count": sum(s["auto_compactions"] for s in ctx), "sessions": len(ctx),
                "detail": "", "rule": "automatic compactions: the session ran out of context"})

    long_ = [s for s in sess.values() if s["first"] is not None and s["last"] - s["first"] > S["marathon_s"]]
    out.append({"signal": "marathon session", "count": len(long_), "sessions": len(long_), "detail": "",
                "rule": f"first to last activity over {S['marathon_s'] // 3600} h: deep work, or stuck"})

    misuse = [s for s in sess.values() if s["misuse"]]
    out.append({"signal": "tool misuse", "count": sum(s["misuse"] for s in misuse), "sessions": len(misuse),
                "detail": "", "rule": "calls refused for how they were made (unread file, wrong parameters)"})

    smooth = [s for s in sess.values() if s["edits"] >= S["smooth_edits"] and not s["blocks"]]
    out.append({"signal": "smooth session", "count": len(smooth), "sessions": len(smooth), "detail": "(the good one)",
                "rule": f"{S['smooth_edits']}+ edits and no blocks: the guardrails stayed out of the way"})
    return out


def summarize_friction(rows, denials, human_waits, n_sessions):
    by_tool, by_family, by_tag = {}, {}, {}
    last_fail = {}
    for r in sorted(rows, key=lambda r: r["ts"]):
        by_tool.setdefault(r["tool"], []).append(r)
        if r["tool"] != "Bash":
            continue
        fam = by_family.setdefault(r["family"], {"durs": [], "errors": 0, "timeouts": 0, "retries": 0, "clamped": 0})
        fam["durs"].append(r["dur"])
        fam["errors"] += r["error"]
        fam["timeouts"] += r["timeout"]
        fam["clamped"] += r["clamped"]
        key = (r["sid"], r["family"])
        if key in last_fail and r["ts"] - last_fail[key] <= 300:
            fam["retries"] += 1
        if r["error"]:
            last_fail[key] = r["ts"]
        for t in r["tags"]:
            tg = by_tag.setdefault(t, {"durs": [], "errors": 0})
            tg["durs"].append(r["dur"])
            tg["errors"] += r["error"]

    def stats(durs):
        return {"n": len(durs), "total_s": round(sum(durs), 1), "p50_s": round(pct(durs, .5) or 0, 1),
                "p90_s": round(pct(durs, .9) or 0, 1)}

    families = [dict(family=k, **stats(v["durs"]), errors=v["errors"], timeouts=v["timeouts"],
                     retries=v["retries"], clamped=v["clamped"]) for k, v in by_family.items()]
    families.sort(key=lambda f: -f["total_s"])
    tags = [dict(tag=k, **stats(v["durs"]), errors=v["errors"]) for k, v in by_tag.items()]
    tags.sort(key=lambda t: -t["total_s"])
    tools = [dict(tool=k, **stats([r["dur"] for r in v]), errors=sum(r["error"] for r in v)) for k, v in by_tool.items()]
    tools.sort(key=lambda t: -t["total_s"])
    bash = [r["dur"] for r in rows if r["tool"] == "Bash"]
    return {
        "sessions": n_sessions,
        "calls_timed": len(rows),
        "bash_wait_s": round(sum(bash), 1),
        "excluded_human_approved": human_waits,
        "tools": tools,
        "families": families,
        "tags": tags,
        "denials": [{"kind": k[0], "what": k[1], "n": n} for k, n in sorted(denials.items(), key=lambda x: -x[1])],
        "method": ("wait = tool_result timestamp - tool_use timestamp; background calls and calls a person "
                   "approved are excluded; Bash waits are capped at the call's timeout; the auto-mode "
                   "classifier's latency is included. Tags overlap: one call can carry several. A compound "
                   "command's family is its heaviest step (tests over gofmt), its tags are every step's. Hook cost "
                   "comes from the hook records Claude Code writes (runs, durationMs, blocks); a block "
                   "has no duration. Signals cover agent sessions only, not the engineer's own terminal."),
    }


def cmd_friction(args):
    root = resolve_root(args.repo)
    files, scope = transcript_files(root, args.days)
    since = time.time() - args.days * 86400
    data = friction(files, since)
    data.update({"repo": str(main_checkout(root)), "days": args.days, "transcripts": len(files), "scope": scope})
    top = args.top

    def render(d):
        L = [f"friction: {d['repo']}, last {d['days']} days, {d['transcripts']} transcripts, {d['sessions']} sessions",
             f"timed calls: {d['calls_timed']}; foreground Bash wait: {fmt_s(d['bash_wait_s'])}; "
             f"excluded (a person approved them): {d['excluded_human_approved']}",
             "", "signals:",
             table([[x["signal"], x["count"], "-" if x["sessions"] is None else x["sessions"], x["detail"][:60]]
                    for x in d["signals"]], ["signal", "count", "sessions", "top cause / detail"]),
             "", "hooks (Claude Code):",
             table([[h["hook"][:32], h["script"][:32], h["n"], fmt_s(h["total_s"]), fmt_s(h["p90_s"]), h["blocks"]]
                    for h in d["hooks"][:top]], ["hook", "runs", "n", "total", "p90", "blocks"])
             if d["hooks"] else "  none recorded",
             "", "by tool:",
             table([[t["tool"], t["n"], fmt_s(t["total_s"]), fmt_s(t["p50_s"]), fmt_s(t["p90_s"]), t["errors"]]
                    for t in d["tools"][:top]], ["tool", "calls", "total", "p50", "p90", "errors"]),
             "", "by workflow tag (Bash):",
             table([[t["tag"], t["n"], fmt_s(t["total_s"]), fmt_s(t["p50_s"]), fmt_s(t["p90_s"]),
                     f"{100 * t['errors'] / t['n']:.0f}%"] for t in d["tags"]],
                   ["tag", "calls", "total", "p50", "p90", "fail"]),
             "", "by command family (Bash):",
             table([[f["family"], f["n"], fmt_s(f["total_s"]), fmt_s(f["p50_s"]), fmt_s(f["p90_s"]),
                     f"{100 * f['errors'] / f['n']:.0f}%", f["retries"], f["timeouts"]]
                    for f in d["families"][:top]],
                   ["family", "calls", "total", "p50", "p90", "fail", "retries", "timeouts"]),
             "", "denials:",
             table([[x["kind"], x["what"], x["n"]] for x in d["denials"][:top]], ["kind", "tool/family", "n"]),
             "", "signal rules:"] + [f"  {x['signal']}: {x['rule']}" for x in d["signals"]] + [
             "", f"method: {d['method']}"]
        return "\n".join(L)

    emit(data, args.json, render)


# ---------------------------------------------------------------- tokens

# What a repo costs an agent in tokens. Nearly all of it is context re-read on every call (cache reads), so
# the cost is context size x calls. Thresholds for the token signals:
TOKEN_SIGNALS = {"heavy_output_tokens": 10000, "rereads": 3, "big_start_tokens": 40000,
                 "repo_instructions_tokens": 4000, "long_session_calls": 300, "long_session_compactions": 2,
                 "inline_scripts": 20, "coordination_pct": 50}
CHARS_PER_TOKEN = 4
FILE_READ_FAMILIES = {"sed", "cat", "head", "tail", "nl"}
INLINE_FAMILIES = {"python3 (inline)", "python (inline)", "node (inline)", "write file (heredoc)", "bash -c",
                   "sh -c", "zsh -c"}
TOKEN_NEEDLES = ('"assistant"', '"user"', '"pr-link"', '"compact_boundary"', '"api-request-shape"')


def est_tokens(chars):
    return chars / CHARS_PER_TOKEN


def read_path(tool, inp, root):
    """The repo file a call reads, relative to the repo, or None. Paths outside the repo are never shown."""
    path = None
    if tool == "Read":
        path = inp.get("file_path")
    elif tool == "Bash":
        cmd = inp.get("command", "")
        cd = re.match(r"^\s*cd\s+(\"[^\"]*\"|'[^']*'|\S+)\s*(?:&&|;)", cmd)
        base = cd.group(1).strip("\"'") if cd else None
        for step in steps(strip_prefix(cmd)):
            if family(step) not in FILE_READ_FAMILIES:
                continue
            try:
                toks = shlex.split(step.split("|")[0])
            except ValueError:
                return None
            if "-i" in toks or any(t.startswith("-i") for t in toks[1:2]):
                return None  # sed -i edits; it doesn't read into the context
            cands = [t for t in toks[1:] if not t.startswith("-") and ("/" in t or "." in t) and "," not in t
                     and not re.fullmatch(r"\d*p|\d+,\d+p|[\d,$]+p?", t)]
            path = cands[-1] if cands else None
            break
        if path and base and not os.path.isabs(path):
            path = os.path.join(base, path)
    if not path:
        return None
    try:
        rel = os.path.relpath(path if os.path.isabs(path) else os.path.join(str(root), path), str(root))
    except ValueError:
        return None
    if rel.startswith(".."):
        return None
    rel = re.sub(r"^\.claude/worktrees/[^/]+/", "", rel)  # the same file in a worktree is the same file
    # A relative path may have been relative to another directory (a scratchpad): keep only repo files.
    return rel if os.path.isabs(path) or (Path(root) / rel).exists() else None


def read_calls(path, root):
    """One transcript as a list of API calls: (ctx, added, meta). `added` is what entered the context since the
    previous call, by (group, detail) in tokens: the previous call's output (exact, from usage, split across its
    blocks by size), tool results, prompts and injected text (characters / 4). The harness's own additions are
    what's left of the measured growth, filled in by attribute()."""
    calls, cur, uses, prs, shape, edits = [], Counter(), {}, set(), None, 0
    msg = None  # the open assistant message: id, ctx, out, thinking, blocks
    reset = False

    def close():
        nonlocal msg
        if not msg:
            return
        added = Counter()
        visible = max(0, msg["out"] - msg["thinking"])
        if msg["thinking"]:
            added[("agent output", "thinking")] += msg["thinking"]
        total_chars = sum(c for _, c in msg["blocks"]) or 1
        for key, chars in msg["blocks"]:
            added[("agent output", key)] += visible * chars / total_chars
        msg["carry"] = added

    try:
        f = open(path, "r", errors="replace")
    except OSError:
        return [], prs, shape, edits
    with f:
        for line in f:
            if not any(n in line for n in TOKEN_NEEDLES):
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            t = r.get("type")
            if t == "pr-link":
                if r.get("prNumber"):
                    prs.add((r.get("prRepository") or "", r["prNumber"]))
                continue
            if t == "api-request-shape":
                shape = (r.get("timestamp") or "", r.get("shape") or {})
                continue
            if t == "system":
                if r.get("subtype") == "compact_boundary":
                    reset = True
                continue
            m = r.get("message")
            if not isinstance(m, dict):
                continue
            content = m.get("content")
            if t == "assistant":
                u = m.get("usage") or {}
                mid = m.get("id")
                if mid and (not msg or msg["id"] != mid) and u:
                    close()
                    g = lambda k: u.get(k) or 0
                    ctx = g("input_tokens") + g("cache_read_input_tokens") + g("cache_creation_input_tokens")
                    carry = msg["carry"] if msg else Counter()
                    added = carry + cur
                    calls.append({"ctx": ctx, "added": added, "reset": reset or not calls, "ts": r.get("timestamp"),
                                  "out": g("output_tokens")})
                    cur, reset = Counter(), False
                    msg = {"id": mid, "out": g("output_tokens"),
                           "thinking": (u.get("output_tokens_details") or {}).get("thinking_tokens") or 0,
                           "blocks": []}
                elif msg and msg["id"] == mid and u:
                    msg["out"] = max(msg["out"], u.get("output_tokens") or 0)
                    calls[-1]["out"] = msg["out"]
                for c in content if isinstance(content, list) else []:
                    if not isinstance(c, dict) or not msg:
                        continue
                    if c.get("type") == "text":
                        msg["blocks"].append(("text", len(c.get("text", ""))))
                    elif c.get("type") == "tool_use":
                        name, inp = c.get("name", "?"), c.get("input") or {}
                        edits += name in EDIT_TOOLS
                        key = f"Bash: {family(inp.get('command', ''))}" if name == "Bash" else name
                        msg["blocks"].append((key, len(json.dumps(inp))))
                        uses[c.get("id")] = (key, read_path(name, inp, root))
            elif t == "user":
                kind = "skills and injected text" if r.get("isMeta") else "your prompts"
                if isinstance(content, str):
                    cur[(kind, "")] += est_tokens(len(content))
                    continue
                for c in content if isinstance(content, list) else []:
                    if not isinstance(c, dict):
                        continue
                    if c.get("type") == "tool_result":
                        key, rp = uses.get(c.get("tool_use_id"), ("?", None))
                        n = est_tokens(len(result_text(c)))
                        cur[("file reads", rp) if rp else ("tool output", key)] += n
                        if calls:
                            calls[-1].setdefault("results", []).append((key, rp, n))
                    elif c.get("type") == "text":
                        cur[(kind, "")] += est_tokens(len(c.get("text", "")))
    return calls, prs, shape, edits


def attribute(calls):
    """Carried tokens by (group, detail): each addition x the calls that re-read it before the next reset.

    A call's growth over the previous one is exact (from usage). Known additions are scaled down if they
    exceed it, and the rest is the harness's own (reminders, attachments). A reset (compaction, clear, or a
    drop in context) starts a new base: up to the session's first context counts as the starting context, the
    rest as the compaction summary. By construction the carried total equals the sum of every call's context."""
    parts, floor, prev = [], None, None
    for c in calls:
        ctx = c["ctx"]
        if c["reset"] or prev is None or ctx < prev:
            floor = ctx if floor is None else floor
            p = Counter({("starting context", ""): min(ctx, floor)})
            if ctx > floor:
                p[("compaction summary", "")] = ctx - floor
            parts.append((p, True))
        else:
            d = ctx - prev
            known = Counter({k: v for k, v in c["added"].items() if v > 0})
            s = sum(known.values())
            if s > d:
                known = Counter({k: v * d / s for k, v in known.items()})
                s = d
            if d - s > 0:
                known[("harness-injected", "")] += d - s
            parts.append((known, False))
        prev = ctx
    carried, later = Counter(), 0
    for p, is_reset in reversed(parts):
        later += 1
        for k, v in p.items():
            carried[k] += v * later
        if is_reset:
            later = 0
    return carried


def instruction_files(root):
    """Instruction files Claude Code loads, with estimated tokens: the repo's (shared) and the engineer's."""
    root = Path(root)
    out, seen = [], set()

    def add(path, scope, note=""):
        path = Path(path)
        if not path.is_file() or path.resolve() in seen:
            return
        seen.add(path.resolve())
        text = path.read_text(errors="replace")
        if scope == REPO and path.name in ("CLAUDE.md", "AGENTS.md", "CLAUDE.local.md"):
            for imp in re.findall(r"^@(\S+)", text, re.M):
                add(path.parent / imp, scope, f"imported by {path.name}")
        cond = text.startswith("---") and re.search(r"^paths:", text.split("\n---", 1)[0], re.M)
        out.append({"file": str(path).replace(str(HOME), "~"), "scope": scope, "tokens": round(est_tokens(len(text))),
                    "note": "loads only for matching paths" if cond else note})

    add(root / "CLAUDE.md", REPO)
    add(root / "AGENTS.md", REPO)
    add(root / "CLAUDE.local.md", ENGINEER)
    for f in sorted((root / ".claude" / "rules").glob("*.md")):
        add(f, REPO)
    add(CLAUDE_DIR / "CLAUDE.md", ENGINEER)
    for f in sorted((CLAUDE_DIR / "rules").glob("*.md")):
        add(f, ENGINEER)
    return out


def origin_slug(root):
    """owner/name of the repo's GitHub origin, or None."""
    rc, out, _ = run(["git", "remote", "get-url", "origin"], cwd=str(root))
    m = re.search(r"github\.com[:/]([\w.-]+/[\w.-]+?)(?:\.git)?$", out.strip()) if rc == 0 else None
    return m.group(1) if m else None


def tokens_report(files, root, top=10):
    slug = origin_slug(root)
    sessions = {}  # parent session id -> totals
    carried = Counter()
    firsts, heavy, rereads, inline = [], Counter(), Counter(), Counter()
    shape = None
    for path in files:
        path = Path(path)
        sub = path.parent.name == "subagents"
        sid = path.parent.parent.name if sub else path.stem
        calls, prs, sh, edits = read_calls(path, root)
        if sh and (shape is None or sh[0] > shape[0]):
            shape = sh
        if not calls:
            continue
        s = sessions.setdefault(sid, {"ctx": 0, "out": 0, "calls": 0, "sub_ctx": 0, "compactions": 0, "prs": set(),
                                      "first": None, "agents": 0, "edits": 0, "sub_edits": 0})
        ctx_total = sum(c["ctx"] for c in calls)
        s["ctx"] += ctx_total
        s["out"] += sum(c["out"] for c in calls)
        s["calls"] += len(calls)
        s["prs"] |= prs
        if sub:
            s["sub_ctx"] += ctx_total
            s["agents"] += 1
            s["sub_edits"] += edits
        else:
            s["edits"] += edits
            s["first"] = calls[0]["ctx"]
            firsts.append(calls[0]["ctx"])
            s["compactions"] += sum(1 for c in calls[1:] if c["reset"])
        carried += attribute(calls)
        reads = Counter()
        for c in calls:
            for key, rp, n in c.get("results", []):
                if n > TOKEN_SIGNALS["heavy_output_tokens"]:
                    heavy[key] += 1
                if rp:
                    reads[rp] += 1
            for (group, key), v in c["added"].items():
                if group == "agent output" and key.startswith("Bash: ") and key[6:] in INLINE_FAMILIES:
                    inline["n"] += 1
                    inline["tokens"] += v
        for rp, n in reads.items():
            if n >= TOKEN_SIGNALS["rereads"]:
                rereads[rp] += 1

    total = sum(carried.values()) or 1
    groups = Counter()
    for (g, _), v in carried.items():
        groups[g] += v
    breakdown = {}
    for g in ("tool output", "file reads", "agent output"):
        rows = [(k, v) for (gg, k), v in carried.items() if gg == g]
        rows.sort(key=lambda x: -x[1])
        breakdown[g] = [{"source": k, "tokens": round(v), "pct": round(100 * v / total, 1)} for k, v in rows[:top]]

    feats = []
    for sid, s in sessions.items():
        n = max(1, len(s["prs"]))
        # A coordinator's agents did the work (made more of the edits than it did): it briefed, reviewed and
        # integrated. A session that did the work itself, with agents only exploring or reviewing, is solo.
        coord = s["agents"] > 0 and s["sub_edits"] > s["edits"]
        # PRs in other repos count too (the session did that work), but are shown apart from this repo's.
        elsewhere = sum(1 for repo, _ in s["prs"] if slug and repo and repo != slug)
        feats.append({"coordinator": coord, "edits": s["edits"], "agent_edits": s["sub_edits"], "prs_elsewhere": elsewhere,"session": sid[:8], "prs": sorted(f"#{num}" for _, num in s["prs"]), "ctx": s["ctx"],
                      "ctx_per_feature": s["ctx"] / n, "out_per_feature": s["out"] / n, "calls": s["calls"],
                      # With agents, the main session coordinates: it briefs, reviews and integrates their work.
                      "coord_per_feature": (s["ctx"] - s["sub_ctx"]) / n if coord else None,
                      "agents_per_feature": s["sub_ctx"] / n if coord else None,
                      "coord_pct": round(100 * (s["ctx"] - s["sub_ctx"]) / max(1, s["ctx"])) if coord else None,
                      "calls_per_feature": s["calls"] / n, "avg_ctx": s["ctx"] / max(1, s["calls"]),
                      "sub_pct": round(100 * s["sub_ctx"] / max(1, s["ctx"])), "agents": s["agents"],
                      "compactions": s["compactions"], "first": s["first"]})
    with_pr = [f for f in feats if f["prs"]]
    without = [f for f in feats if not f["prs"]]

    def dist(xs):
        xs = sorted(xs)
        return {"median": statistics.median(xs), "p90": pct(xs, 0.9)} if xs else None

    per_feature = {
        "features": sum(len(f["prs"]) for f in with_pr), "sessions": len(with_pr),
        "elsewhere": sum(f["prs_elsewhere"] for f in with_pr),
        "ctx": dist([f["ctx_per_feature"] for f in with_pr]), "out": dist([f["out_per_feature"] for f in with_pr]),
        "calls": dist([f["calls_per_feature"] for f in with_pr]),
        "avg_ctx": dist([f["avg_ctx"] for f in with_pr]),
        "sub_pct": dist([f["sub_pct"] for f in with_pr]),
        "coord": dist([f["coord_per_feature"] for f in with_pr if f["coordinator"]]),
        "agents": dist([f["agents_per_feature"] for f in with_pr if f["coordinator"]]),
        "orchestrated": sum(1 for f in with_pr if f["coordinator"]),
        "no_pr_sessions": len(without), "no_pr_ctx": dist([f["ctx"] for f in without]),
    }

    start = {"first_call": dist(firsts), "system_chars": None, "tools": [], "instructions": instruction_files(root)}
    if shape:
        sh = shape[1]
        start["system_chars"] = sum(len(b.get("text", "")) if isinstance(b, dict) else len(str(b))
                                    for b in sh.get("system") or [])
        tools = [{"tool": t.get("name", "?"), "tokens": round(est_tokens(len(json.dumps(t)))),
                  "scope": ENGINEER if str(t.get("name", "")).startswith("mcp__") else "harness"}
                 for t in sh.get("tools") or [] if isinstance(t, dict)]
        tools.sort(key=lambda x: -x["tokens"])
        start["tools"] = tools
        start["tools_tokens"] = sum(t["tokens"] for t in tools)

    sigs = []

    def sig(name, count, sessions_n, detail):
        sigs.append({"signal": name, "count": count, "sessions": sessions_n, "detail": detail})

    if heavy:
        k, n = heavy.most_common(1)[0]
        sig("heavy output", sum(heavy.values()), None,
            f"results over {TOKEN_SIGNALS['heavy_output_tokens'] // 1000}k tokens; top: {k} ({n})")
    if rereads:
        k, n = rereads.most_common(1)[0]
        sig("re-reads", sum(rereads.values()), None,
            f"a file read {TOKEN_SIGNALS['rereads']}+ times in a session; top: {k} ({n} sessions)")
    big = [f for f in feats if f["first"] and f["first"] > TOKEN_SIGNALS["big_start_tokens"]]
    if big:
        sig("big start", len(big), len(big), f"first-call context over {TOKEN_SIGNALS['big_start_tokens'] // 1000}k; "
            f"median {fmt_tokens(pct([f['first'] for f in big], 0.5))}")
    repo_instr = sum(i["tokens"] for i in start["instructions"] if i["scope"] == REPO and not i["note"].startswith("loads only"))
    if repo_instr > TOKEN_SIGNALS["repo_instructions_tokens"]:
        sig("long instructions", 1, None, f"the repo's instruction files load {fmt_tokens(repo_instr)} every call")
    # A session that runs agents is a coordinator: its length isn't one feature's, so it gets its own signal.
    long_s = [f for f in with_pr if not f["coordinator"] and (f["calls_per_feature"] > TOKEN_SIGNALS["long_session_calls"]
              or f["compactions"] >= TOKEN_SIGNALS["long_session_compactions"])]
    if long_s:
        sig("long session", len(long_s), len(long_s),
            f"one feature took over {TOKEN_SIGNALS['long_session_calls']} calls or "
            f"{TOKEN_SIGNALS['long_session_compactions']}+ compactions in a session that did the work itself")
    heavy_c = [f for f in with_pr if f["coordinator"] and f["coord_pct"] > TOKEN_SIGNALS["coordination_pct"]]
    if heavy_c:
        top_c = max(heavy_c, key=lambda f: f["ctx"])
        sig("heavy coordination", len(heavy_c), len(heavy_c),
            f"coordinating cost more than the agents' work; top: {top_c['session']}, {top_c['coord_pct']}% of "
            f"{fmt_tokens(top_c['ctx'])} for {len(top_c['prs'])} PRs, {top_c['compactions']} compactions")
    if inline["n"] >= TOKEN_SIGNALS["inline_scripts"]:
        sig("inline scripts", int(inline["n"]), None,
            f"{fmt_tokens(inline['tokens'])} tokens of scripts written inline; a committed script is cheaper")

    return {"context_tokens": round(total), "groups": [{"source": g, "tokens": round(v), "pct": round(100 * v / total, 1)}
                                                        for g, v in groups.most_common()],
            "breakdown": breakdown, "per_feature": per_feature,
            "features": sorted(with_pr, key=lambda f: -f["ctx"])[:top], "start": start, "signals": sigs,
            "sessions": len(sessions)}


def fmt_tokens(v):
    if v is None:
        return "-"
    for unit, div in (("B", 1e9), ("M", 1e6), ("k", 1e3)):
        if abs(v) >= div:
            return f"{v / div:.1f}{unit}"
    return f"{v:.0f}"


def cmd_tokens(args):
    root = resolve_root(args.repo)
    files, scope = transcript_files(root, args.days)
    data = tokens_report(files, root, args.top)
    data.update({"repo": str(main_checkout(root)), "days": args.days, "transcripts": len(files),
                 "method": ("context tokens = input + cache read + cache write of every call. Each call's growth "
                            "over the previous call is exact; it is split into the previous call's output (from "
                            "usage), tool results, prompts and injected text (characters / 4), and the rest is "
                            "the harness's. Carried = what was added x the calls that re-read it before the next "
                            "compaction. Paths outside the repo are never shown, and no prompt or output text is "
                            "read into the report.")})
    top = args.top

    def render(d):
        pf = d["per_feature"]
        dm = lambda x, k="median": fmt_tokens(x[k]) if x else "-"
        L = [f"tokens: {d['repo']}, last {d['days']} days, {d['transcripts']} transcripts, {d['sessions']} sessions; "
             f"{fmt_tokens(d['context_tokens'])} context tokens",
             "", f"per feature ({pf['features']} PRs from {pf['sessions']} sessions"
                 + (f", {pf['elsewhere']} of them in other repos" if pf["elsewhere"] else "")
                 + "; a feature = a PR a session opened):",
             table([["context tokens", dm(pf["ctx"]), dm(pf["ctx"], "p90")],
                    ["output tokens", dm(pf["out"]), dm(pf["out"], "p90")],
                    ["calls", dm(pf["calls"]), dm(pf["calls"], "p90")],
                    ["context per call", dm(pf["avg_ctx"]), dm(pf["avg_ctx"], "p90")],
                    ["subagents' share", f"{pf['sub_pct']['median']:.0f}%" if pf["sub_pct"] else "-",
                     f"{pf['sub_pct']['p90']:.0f}%" if pf["sub_pct"] else "-"]]
                   + ([[f"  coordinating ({pf['orchestrated']} sessions whose agents did the work)", dm(pf["coord"]),
                        dm(pf["coord"], "p90")],
                       ["  agents' work", dm(pf["agents"]), dm(pf["agents"], "p90")]] if pf["orchestrated"] else []),
                   ["", "median", "p90"]),
             f"sessions without a PR: {pf['no_pr_sessions']} (median {dm(pf['no_pr_ctx'])} context tokens)",
             "", "signals:",
             table([[x["signal"], x["count"], "-" if x["sessions"] is None else x["sessions"], x["detail"][:100]]
                    for x in d["signals"]], ["signal", "count", "sessions", "detail"]) if d["signals"] else "  none",
             "", "where the context goes (carried = added x calls that re-read it):",
             table([[g["source"], fmt_tokens(g["tokens"]), f"{g['pct']}%"] for g in d["groups"]],
                   ["source", "carried", "share"])]
        for g in ("tool output", "file reads", "agent output"):
            if d["breakdown"][g]:
                L += ["", f"{g}:", table([[r["source"] or "?", fmt_tokens(r["tokens"]), f"{r['pct']}%"]
                                          for r in d["breakdown"][g]], ["source", "carried", "share"])]
        st = d["start"]
        L += ["", f"starting context: first call median {dm(st['first_call'])}"
                  + (f", tools {fmt_tokens(st.get('tools_tokens'))}" if st["tools"] else "")
                  + (f", system {fmt_tokens(est_tokens(st['system_chars']))}" if st["system_chars"] else "")]
        if st["tools"]:
            L.append(table([[t["tool"][:40], fmt_tokens(t["tokens"]), f"[{t['scope']}]"] for t in st["tools"][:5]],
                           ["largest tools", "tokens", "scope"]))
        if st["instructions"]:
            L.append(table([[i["file"][-60:], fmt_tokens(i["tokens"]), f"[{i['scope']}]", i["note"]]
                            for i in st["instructions"]], ["instruction file", "tokens", "scope", ""]))
        if d["features"]:
            L += ["", "largest features:",
                  table([[f["session"], f"{len(f['prs'])}" + (f" ({f['prs_elsewhere']} elsewhere)" if f["prs_elsewhere"] else ""),
                          fmt_tokens(f["ctx"]), f["calls"], fmt_tokens(f["avg_ctx"]),
                          f["compactions"], f"{f['agents']} ({f['agent_edits']} edits)", f["edits"],
                          f"coordinator, {f['coord_pct']}%" if f["coordinator"] else "did the work"]
                         for f in d["features"][:top]],
                        ["session", "PRs", "context", "calls", "per call", "compactions", "agents", "own edits",
                         "role"])]
        L += ["", "signal rules: " + ", ".join(f"{k}={v}" for k, v in TOKEN_SIGNALS.items()),
              f"method: {d['method']}"]
        return "\n".join(L)

    emit(data, args.json, render)


# ---------------------------------------------------------------- bench

def git_state(root):
    rc, sha, _ = run(["git", "rev-parse", "--short", "HEAD"], cwd=root)
    rc2, st, _ = run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=root)
    return (sha.strip() if rc == 0 else None), (bool(st.strip()) if rc2 == 0 else None)


def bench_ledger(root):
    return state_path(root, "bench.jsonl")


def read_ledger(root):
    p = bench_ledger(root)
    out = []
    if p.exists():
        for line in p.read_text().splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


def run_bench(command, cwd, runs, warmup, prepare=None):
    """Time each run, and count its output: what a command prints is what an agent reads into its context."""
    times, codes, out_bytes, tail = [], [], [], ""
    for i in range(warmup + runs):
        if prepare:
            subprocess.run(prepare, shell=True, cwd=cwd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        t0 = time.perf_counter()
        p = subprocess.run(command, shell=True, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        dt = time.perf_counter() - t0
        if i >= warmup:
            times.append(dt)
            codes.append(p.returncode)
            out_bytes.append(len(p.stdout or b"") + len(p.stderr or b""))
            if p.returncode != 0:
                tail = "\n".join((p.stderr or b"").decode(errors="replace").strip().splitlines()[-5:])
    return times, codes, out_bytes, tail


def compare(records, name):
    recs = [r for r in records if r["name"] == name]
    if not recs:
        return None
    base = next((r for r in recs if r.get("baseline")), recs[0])
    latest = recs[-1]
    delta = None
    if base is not latest and base["median_s"]:
        delta = round(100 * (latest["median_s"] - base["median_s"]) / base["median_s"], 1)
    return {"name": name, "baseline": base, "latest": latest, "delta_pct": delta, "runs_recorded": len(recs)}


def cmd_bench(args):
    root = resolve_root(args.repo)
    if args.list:
        names = []
        for r in read_ledger(root):
            if r["name"] not in names:
                names.append(r["name"])
        data = [compare(read_ledger(root), n) for n in names]

        def render(d):
            return f"ledger: {bench_ledger(root)}\n" + table(
                [[c["name"], fmt_s(c["baseline"]["median_s"]), fmt_s(c["latest"]["median_s"]),
                  "-" if c["delta_pct"] is None else f"{c['delta_pct']:+.1f}%", c["runs_recorded"],
                  c["latest"]["at"][:10]] for c in d],
                ["name", "baseline", "latest", "delta", "records", "last"])
        return emit(data, args.json, render)
    if not args.name:
        sys.exit("bench: give a name (and a command after --), or --list")
    if args.compare:
        c = compare(read_ledger(root), args.name)
        if not c:
            sys.exit(f"bench: no records named {args.name!r} in {bench_ledger(root)}")

        def render(c):
            b, l = c["baseline"], c["latest"]
            L = [f"{c['name']}: baseline {fmt_s(b['median_s'])} (p90 {fmt_s(b['p90_s'])}, {b['sha']}, {b['at'][:16]})",
                 f"{' ' * len(c['name'])}  latest   {fmt_s(l['median_s'])} (p90 {fmt_s(l['p90_s'])}, {l['sha']}, {l['at'][:16]})",
                 "delta: " + ("-" if c["delta_pct"] is None else f"{c['delta_pct']:+.1f}% median")]
            if b.get("out_bytes") is not None and l.get("out_bytes") is not None:
                L.append(f"output: ≈ {fmt_tokens(est_tokens(b['out_bytes']))} → {fmt_tokens(est_tokens(l['out_bytes']))} "
                         "tokens for an agent that reads it")
            if b.get("host") != l.get("host"):
                L.append("warning: different machines; the delta isn't comparable")
            if b.get("command") != l.get("command"):
                L.append("warning: different commands; the delta isn't comparable")
            if l.get("dirty"):
                L.append("note: the latest run was on a dirty tree")
            return "\n".join(L)
        return emit(c, args.json, render)
    argv = getattr(args, "cmd_argv", [])
    command = argv[0] if len(argv) == 1 else shlex.join(argv)
    if not command.strip():
        sys.exit("bench: give the command after --")
    cwd = str(Path(args.cwd).resolve()) if args.cwd else str(root)
    times, codes, out_bytes, tail = run_bench(command, cwd, args.runs, args.warmup, args.prepare)
    sha, dirty = git_state(cwd)  # the code that ran: a worktree passed as --cwd, not --repo's checkout
    rec = {
        "name": args.name, "command": command, "prepare": args.prepare, "cwd": cwd, "sha": sha, "dirty": dirty,
        "host": socket.gethostname(), "os": f"{platform.system()} {platform.release()} {platform.machine()}",
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "warmup": args.warmup,
        "runs_s": [round(t, 3) for t in times], "exit_codes": codes,
        "median_s": round(statistics.median(times), 3), "p90_s": round(pct(times, .9), 3),
        "min_s": round(min(times), 3), "max_s": round(max(times), 3),
        "out_bytes": int(statistics.median(out_bytes)),
        "baseline": bool(args.baseline),
    }
    if not args.dry_run:
        with open(bench_ledger(root), "a") as f:
            f.write(json.dumps(rec) + "\n")
    c = compare(read_ledger(root), args.name) if not args.dry_run else None
    data = {"record": rec, "compare": c, "stderr_tail": tail}

    def render(d):
        r = d["record"]
        L = [f"{r['name']}: median {fmt_s(r['median_s'])}, p90 {fmt_s(r['p90_s'])}, min {fmt_s(r['min_s'])}, "
             f"max {fmt_s(r['max_s'])} over {len(r['runs_s'])} runs (+{r['warmup']} warm-up) at {r['sha']}"
             + (" (dirty tree)" if r["dirty"] else ""),
             f"output: {r['out_bytes']:,} bytes ≈ {fmt_tokens(est_tokens(r['out_bytes']))} tokens for an agent that reads it"]
        if any(r["exit_codes"]):
            L.append(f"exit codes: {r['exit_codes']} — a failing command's timing isn't a valid baseline")
            if d["stderr_tail"]:
                L.append("stderr (last lines):\n  " + d["stderr_tail"].replace("\n", "\n  "))
        cc = d["compare"]
        if cc and cc["delta_pct"] is not None:
            L.append(f"vs baseline ({cc['baseline']['at'][:10]}, {cc['baseline']['sha']}): "
                     f"{fmt_s(cc['baseline']['median_s'])} → {fmt_s(r['median_s'])} ({cc['delta_pct']:+.1f}%)")
        if cc and cc["baseline"] is not cc["latest"] and cc["baseline"].get("out_bytes") is not None:
            L.append(f"output vs baseline: ≈ {fmt_tokens(est_tokens(cc['baseline']['out_bytes']))} → "
                     f"{fmt_tokens(est_tokens(r['out_bytes']))} tokens")
        L.append(f"ledger: {bench_ledger(root)}" if not args.dry_run else "dry run: not recorded")
        return "\n".join(L)

    emit(data, args.json, render)


# ---------------------------------------------------------------- ci

def gh_json(argv, timeout=60):
    rc, out, err = run(["gh"] + argv, timeout=timeout)
    if rc != 0:
        sys.exit(f"gh {' '.join(argv[:3])} failed: {err.strip()[:300]}")
    return json.loads(out or "[]")


def ci_summary(runs_json):
    by = {}
    for r in runs_json:
        if r.get("status") != "completed":
            continue
        name = r.get("workflowName") or "(unnamed)"
        w = by.setdefault(name, {"durs": [], "n": 0, "failed": 0, "cancelled": 0, "reruns": 0, "outliers": 0})
        w["n"] += 1
        s, u = parse_ts(r.get("startedAt")), parse_ts(r.get("updatedAt"))
        if s and u and u >= s:
            # updatedAt moves when a run is touched later; past GitHub's 6 h job limit it isn't a duration
            if u - s > CI_MAX_RUN_S:
                w["outliers"] += 1
            else:
                w["durs"].append(u - s)
        if r.get("conclusion") in FAILED_CONCLUSIONS:
            w["failed"] += 1
        if r.get("conclusion") == "cancelled":
            w["cancelled"] += 1
        if (r.get("attempt") or 1) > 1:
            w["reruns"] += 1
    out = []
    for name, w in by.items():
        out.append({"workflow": name, "runs": w["n"], "p50_s": pct(w["durs"], .5), "p90_s": pct(w["durs"], .9),
                    "total_s": round(sum(w["durs"])), "outliers": w["outliers"],
                    "fail_pct": round(100 * w["failed"] / w["n"], 1), "cancel_pct": round(100 * w["cancelled"] / w["n"], 1),
                    "rerun_pct": round(100 * w["reruns"] / w["n"], 1)})
    out.sort(key=lambda w: -w["total_s"])
    return out


def cmd_ci(args):
    root = resolve_root(args.repo_path)
    slug = args.repo or github_slug(root)
    if not slug:
        sys.exit("ci: no GitHub remote; pass --repo owner/name")
    # GitHub returns at most 1000 runs per filtered query: fetch day by day, halving any window that hits it.
    fields = "workflowName,status,conclusion,startedAt,updatedAt,attempt,event,headBranch"
    runs, capped = [], []

    def fetch(a, b):
        span = f"{a:%Y-%m-%dT%H:%M:%SZ}..{b:%Y-%m-%dT%H:%M:%SZ}"
        chunk = gh_json(["run", "list", "-R", slug, "-L", "1000", "--created", span, "--json", fields], 300)
        if len(chunk) >= 1000 and (b - a) > timedelta(minutes=30):
            mid = a + (b - a) / 2
            fetch(a, mid)
            fetch(mid + timedelta(seconds=1), b)
            return
        print(f"  ci: {span}: {len(chunk)} runs", file=sys.stderr)
        if len(chunk) >= 1000:
            capped.append(span)
        runs.extend(chunk)

    now = datetime.now(timezone.utc).replace(microsecond=0)
    day = (now - timedelta(days=args.days - 1)).replace(hour=0, minute=0, second=0)
    while day <= now:
        fetch(day, min(day + timedelta(days=1) - timedelta(seconds=1), now))
        day += timedelta(days=1)
    data = {"repo": slug, "days": args.days, "runs_fetched": len(runs), "capped_windows": capped,
            "workflows": ci_summary(runs),
            "method": "duration = updatedAt - startedAt of completed runs (wall clock of the run, jobs in "
                      "parallel count once; run-level queue time isn't in gh's data); durations over 6 h are "
                      "updatedAt artifacts and are excluded (column 'excl'); rerun = attempt > 1 "
                      "(gh lists the latest attempt)"}

    def render(d):
        L = [f"CI: {d['repo']}, last {d['days']} days, {d['runs_fetched']} runs"
             + (f" (GitHub's 1000-run cap still hit in {', '.join(d['capped_windows'])}: those windows are truncated)"
                if d["capped_windows"] else ""),
             table([[w["workflow"][:44], w["runs"], fmt_s(w["p50_s"]), fmt_s(w["p90_s"]), fmt_s(w["total_s"]),
                     f"{w['fail_pct']}%", f"{w['rerun_pct']}%", w["outliers"]] for w in d["workflows"][:args.top]],
                   ["workflow", "runs", "p50", "p90", "total", "fail", "rerun", "excl"]),
             f"method: {d['method']}"]
        return "\n".join(L)

    emit(data, args.json, render)


# ---------------------------------------------------------------- check (SessionStart hook)

def quick_findings(root):
    """The cheap subset: no network, no transcript reads, a few subprocesses at most."""
    out = []
    res = ai_audit(root, include_global=False)
    for f in res["findings"]:
        if f["severity"] in ("fail", "warn") and f["kind"] in (
                "agent-no-frontmatter", "skill-no-frontmatter", "hook-missing-script", "hook-unwired",
                "broken-reference", "repo-setup-missing", "mcp-duplicate"):
            tag = "[repo]" if f["scope"] == REPO else "[your setup]"
            out.append(f"{tag} {f['kind']}: {f['where']}: {f['detail']}")
    stack = detect_stack(root)
    for t in toolchains(root, stack):
        if t["status"] == "mismatch":
            out.append(f"[your setup] toolchain: {t['tool']} {t['active']} active, {t['source']} pins {t['pinned']}")
    for sd in stale_deps(root, stack):
        if sd["status"] != "not installed":
            out.append(f"[your setup] deps: {sd['lockfile']} is newer than the install ({sd['fix']})")
    return sorted(out, key=lambda line: not line.startswith("[repo]"))


def cmd_check(args):
    try:
        cwd = args.repo
        if args.hook and not cwd:
            try:
                payload = json.loads(sys.stdin.read() or "{}")
            except ValueError:
                payload = {}
            cwd = payload.get("cwd")
        start = Path(cwd or os.getcwd())
        root = git_root(start)
        if root is None or root == HOME:
            return
        items = quick_findings(root)
        if not items:
            if not args.hook:
                print("devx: no setup issues found")
            return
        repo = [i for i in items if i.startswith("[repo]")]
        mine = [i for i in items if not i.startswith("[repo]")]
        shown = repo[:5 - min(len(mine), 2)]
        shown += mine[:5 - len(shown)]
        more = len(items) - len(shown)
        text = ("devx found setup issues ([repo] = shared, affects everyone; [your setup] = this engineer's "
                "machine or personal config). Mention them only if they bear on the task; /devx ai or /devx env "
                "has detail:\n- " + "\n- ".join(shown)
                + (f"\n- …and {more} more" if more else ""))
        if args.hook:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}}))
        else:
            print(text)
    except Exception as e:  # never block a session
        if not args.hook:
            print(f"devx check failed: {e}", file=sys.stderr)


# ---------------------------------------------------------------- main

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p, repo=True):
        if repo:
            p.add_argument("--repo", help="repo path (default: the current directory's repo)")
        p.add_argument("--json", action="store_true")
        return p

    p = common(sub.add_parser("env", help="workspace, stack, toolchains, env keys, deps, docker"))
    p.add_argument("--no-docker", action="store_true")
    p.set_defaults(fn=cmd_env)

    p = common(sub.add_parser("ports", help="TCP listeners and the repo each runs from"))
    p.add_argument("--port", type=int, action="append", help="only this port (repeatable)")
    p.set_defaults(fn=cmd_ports)

    p = common(sub.add_parser("ai", help="agent setup audit"))
    p.add_argument("--no-global", action="store_true", help="skip ~/.claude checks")
    p.set_defaults(fn=cmd_ai)

    p = common(sub.add_parser("friction", help="signals, hook cost and waits from agent sessions (transcripts)"))
    p.add_argument("--days", type=int, default=30)
    p.add_argument("--top", type=int, default=20)
    p.set_defaults(fn=cmd_friction)

    p = common(sub.add_parser("tokens", help="token cost per feature and where the context goes (transcripts)"))
    p.add_argument("--days", type=int, default=30)
    p.add_argument("--top", type=int, default=10)
    p.set_defaults(fn=cmd_tokens)

    p = common(sub.add_parser("bench", help="time a workflow; keep a ledger"))
    p.add_argument("name", nargs="?", help="workflow name; the command to time follows --")
    p.add_argument("--runs", type=int, default=5)
    p.add_argument("--warmup", type=int, default=1)
    p.add_argument("--prepare", help="shell command run before every run (e.g. clear a cache for a cold run)")
    p.add_argument("--cwd", help="directory to run in (default: repo root)")
    p.add_argument("--baseline", action="store_true", help="mark this run as the baseline")
    p.add_argument("--compare", action="store_true", help="latest vs baseline for NAME, no run")
    p.add_argument("--list", action="store_true", help="every benchmark in the ledger")
    p.add_argument("--dry-run", action="store_true", help="time it without recording")
    p.set_defaults(fn=cmd_bench)

    p = common(sub.add_parser("ci", help="GitHub Actions stats (read-only)"), repo=False)
    p.add_argument("--repo", help="owner/name (default: the origin remote)")
    p.add_argument("--repo-path", help="local repo path, for the remote")
    p.add_argument("--days", type=int, default=14)
    p.add_argument("--top", type=int, default=15)
    p.set_defaults(fn=cmd_ci)

    p = sub.add_parser("check", help="cheap setup check; --hook for SessionStart")
    p.add_argument("--repo")
    p.add_argument("--hook", action="store_true")
    p.set_defaults(fn=cmd_check)

    argv = list(sys.argv[1:] if argv is None else argv)
    command = []
    if argv[:1] == ["bench"] and "--" in argv:
        i = argv.index("--")
        argv, command = argv[:i], argv[i + 1:]
    args = ap.parse_args(argv)
    if args.cmd == "bench":
        args.cmd_argv = command
    args.fn(args)


if __name__ == "__main__":
    main()
