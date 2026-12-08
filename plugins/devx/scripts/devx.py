#!/usr/bin/env python3
"""devx: facts for the devx agent (developer experience and platform engineering).

Each subcommand gathers evidence; the agent interprets it. Nothing here changes a repo.

  env       workspace layer, stack, toolchain pins, env-file keys, stale deps, docker
  ports     TCP listeners with the repo each one runs from
  ai        agent setup of a repo: instructions, agents, skills, hooks, MCP, per-repo plugins
  friction  where agent sessions spent time in this repo (Claude Code transcripts)
  agents    agent effectiveness: output per session, tool errors, steering, compactions, tokens
  bench     time a workflow and keep a ledger; --compare against the baseline
  ci        GitHub Actions duration, failure and rerun rates per workflow (read-only)
  pr        merged-PR flow: time to first review, review to merge, lead time (read-only)
  score     one scorecard from the latest bench, friction, ci and pr results
  check     cheap subset for the SessionStart hook (--hook), silent when the repo is clean

Stdlib only. Text output by default, --json for machine use.
"""
import argparse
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


def save_state(root, name, data):
    data = dict(data, saved_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    state_path(root, name).write_text(json.dumps(data, indent=2, default=str))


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


def cmd_ports(args):
    rc, out, err = run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-F", "pcn"], timeout=15)
    if rc not in (0, 1):
        print(f"lsof failed: {err.strip()}", file=sys.stderr)
        sys.exit(1)
    listeners = parse_lsof_listen(out)
    if args.port:
        listeners = [entry for entry in listeners if entry["port"] in args.port]
    pids = sorted({entry["pid"] for entry in listeners})
    cwds = {}
    if pids:
        _, cout, _ = run(["lsof", "-a", "-p", ",".join(map(str, pids)), "-d", "cwd", "-F", "pn"], timeout=15)
        cwds = parse_lsof_cwd(cout)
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
        entry["orphan"] = bool(cwd) and (
            any(t in cwd for t in (".orca-trash", "/.Trash/", "(deleted)")) or not Path(cwd).exists())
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
                "ORPHAN = runs from a deleted or trashed directory)\n")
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
    ("lint", re.compile(r"\b(?:eslint|lint)\b")),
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
    r"|set\s+-[a-z]+\s*(?:&&|;)\s*"
    r")+"
)
DEEP = {"npm": 2, "pnpm": 2, "yarn": 2, "npx": 1, "git": 1, "docker": 1, "kubectl": 1, "go": 1,
        "cargo": 1, "make": 1, "terraform": 1, "gcloud": 2, "gh": 2, "firebase": 1, "uv": 1,
        "pip": 1, "orca": 2, "brew": 1, "bun": 2}


def family(command):
    """A stable, privacy-safe key for a shell command: program + subcommand, no arguments."""
    first = re.sub(r"\s*\n\s*", " ; ", command.strip())[:400]
    prev = None
    while prev != first:
        prev = first
        first = PREFIX.sub("", first)
        first = re.sub(r"^\s*(?:&&|\|\||;)\s*", "", first)
    if re.match(r"^\s*(for|while|until)\b", first):
        return "loop (for/while)"
    if re.match(r"^\s*cat\s*>", first) or re.match(r"^\s*cat\s+<<", first):
        return "write file (heredoc)"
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
    needles = ('"tool_use"', '"tool_result"', "toolDenialKind")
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


def friction(files, since_ts):
    rows = []
    denials = {}
    human_waits = 0
    sessions = set()
    for path in files:
        pending = {}
        for d in iter_records(path):
            ts = parse_ts(d.get("timestamp"))
            if ts is None or ts < since_ts:
                continue
            msg = d.get("message") or {}
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            if d.get("type") == "assistant":
                for b in content:
                    if b.get("type") == "tool_use":
                        inp = b.get("input") or {}
                        pending[b.get("id")] = (b.get("name"), inp, ts, d.get("sessionId"))
            elif d.get("type") == "user":
                pdec = d.get("permissionDecision") or {}
                for b in content:
                    if b.get("type") != "tool_result" or b.get("tool_use_id") not in pending:
                        continue
                    tool, inp, t0, sid = pending.pop(b["tool_use_id"])
                    sessions.add(sid)
                    if tool in HUMAN_TOOLS:
                        continue
                    kind = d.get("toolDenialKind")
                    if kind or pdec.get("decision") == "reject":
                        k = (kind or pdec.get("source") or "reject",
                             family(inp.get("command", "")) if tool == "Bash" else tool)
                        denials[k] = denials.get(k, 0) + 1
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
                        "tool": tool, "dur": dur, "clamped": clamped, "ts": t0, "sid": sid,
                        "error": bool(b.get("is_error")),
                        "timeout": bool(tur.get("timedOutAfterMs")) or bool(tur.get("interrupted")),
                    }
                    if tool == "Bash":
                        cmd = inp.get("command", "")
                        row["family"] = family(cmd)
                        row["tags"] = tags_for(cmd)
                    rows.append(row)
    return summarize_friction(rows, denials, human_waits, len(sessions))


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
                   "classifier's latency is included. Tags overlap: one call can carry several."),
    }


def cmd_friction(args):
    root = resolve_root(args.repo)
    files, scope = transcript_files(root, args.days)
    since = time.time() - args.days * 86400
    data = friction(files, since)
    data.update({"repo": str(main_checkout(root)), "days": args.days, "transcripts": len(files), "scope": scope})
    save_state(root, "friction.json", data)
    top = args.top

    def render(d):
        L = [f"friction: {d['repo']}, last {d['days']} days, {d['transcripts']} transcripts, {d['sessions']} sessions",
             f"timed calls: {d['calls_timed']}; foreground Bash wait: {fmt_s(d['bash_wait_s'])}; "
             f"excluded (a person approved them): {d['excluded_human_approved']}",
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
             "", f"method: {d['method']}"]
        return "\n".join(L)

    emit(data, args.json, render)


# ---------------------------------------------------------------- agents (effectiveness)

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


def effectiveness(files, since_ts):
    """Per-session outcomes, quality and steering signals from Claude Code transcripts."""
    sessions = []
    for path in files:
        sub = "subagents" in Path(path).parts
        s = {"subagent": sub, "first": None, "last": None, "prompts": 0, "tool_calls": 0, "errors": {},
             "edits": 0, "edit_errors": 0, "commits": 0, "prs": set(), "interrupts": 0, "compactions": 0,
             "auto_compactions": 0, "rejections": 0, "msg_ids": set(), "tok_in": 0, "tok_cache_read": 0,
             "tok_out": 0, "cost_usd": None, "agents_spawned": 0}
        pending = {}
        try:
            fh = open(path, "r", errors="replace")
        except OSError:
            continue
        with fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                ts = parse_ts(d.get("timestamp"))
                if ts is not None and ts < since_ts:
                    continue
                if ts is not None:
                    s["first"] = ts if s["first"] is None else min(s["first"], ts)
                    s["last"] = ts if s["last"] is None else max(s["last"], ts)
                t = d.get("type")
                if t == "pr-link" and d.get("prUrl"):
                    s["prs"].add(d["prUrl"])
                elif t == "cost-state" and d.get("totalCostUSD") is not None:
                    s["cost_usd"] = max(s["cost_usd"] or 0, float(d["totalCostUSD"]))
                elif t == "system" and d.get("subtype") == "compact_boundary":
                    s["compactions"] += 1
                    if (d.get("compactMetadata") or {}).get("trigger") == "auto":
                        s["auto_compactions"] += 1
                msg = d.get("message") or {}
                content = msg.get("content")
                if t == "assistant":
                    mid, usage = msg.get("id"), msg.get("usage")
                    if isinstance(usage, dict) and mid and mid not in s["msg_ids"]:
                        s["msg_ids"].add(mid)
                        s["tok_in"] += (usage.get("input_tokens") or 0) + (usage.get("cache_creation_input_tokens") or 0)
                        s["tok_cache_read"] += usage.get("cache_read_input_tokens") or 0
                        s["tok_out"] += usage.get("output_tokens") or 0
                    for b in content if isinstance(content, list) else []:
                        if b.get("type") == "tool_use":
                            pending[b.get("id")] = (b.get("name"), b.get("input") or {})
                elif t == "user":
                    if isinstance(content, str):
                        if not d.get("isMeta") and not d.get("isCompactSummary") and not content.startswith("<"):
                            s["prompts"] += 1
                        continue
                    for b in content if isinstance(content, list) else []:
                        if b.get("type") == "text" and "Request interrupted" in b.get("text", ""):
                            s["interrupts"] += 1
                        if b.get("type") != "tool_result" or b.get("tool_use_id") not in pending:
                            continue
                        tool, inp = pending.pop(b["tool_use_id"])
                        s["tool_calls"] += 1
                        if tool == "Agent":
                            s["agents_spawned"] += 1
                        if tool in ("Edit", "MultiEdit", "Write", "NotebookEdit"):
                            s["edits"] += 1
                        if b.get("is_error"):
                            text = result_text(b)
                            cls = error_class(text)
                            s["errors"][cls] = s["errors"].get(cls, 0) + 1
                            if tool in ("Edit", "MultiEdit", "Write", "NotebookEdit"):
                                s["edit_errors"] += 1
                            if cls == "denied" and ("doesn't want to proceed" in text or "rejected" in text):
                                s["rejections"] += 1
                        elif tool == "Bash" and TAGS[0][1].search(inp.get("command", "")):
                            s["commits"] += 1
        if s["first"] is None:
            continue
        s["pr_urls"] = sorted(s.pop("prs"))
        s["prs"] = len(s["pr_urls"])
        del s["msg_ids"]
        sessions.append(s)
    return summarize_effectiveness(sessions)


def summarize_effectiveness(sessions):
    main = [s for s in sessions if not s["subagent"]]
    subs = [s for s in sessions if s["subagent"]]
    allx = sessions

    def tot(key, rows=allx):
        return sum(r[key] for r in rows)

    errors = {}
    for r in allx:
        for k, v in r["errors"].items():
            errors[k] = errors.get(k, 0) + v
    calls = tot("tool_calls")
    prs = len({u for r in main for u in r["pr_urls"]})
    commits = tot("commits")
    durations = [r["last"] - r["first"] for r in main]
    costed = [r for r in main if r["cost_usd"] is not None]
    tok_in, tok_out, tok_cr = tot("tok_in"), tot("tok_out"), tot("tok_cache_read")
    return {
        "sessions": len(main), "subagent_runs": len(subs),
        "prompts": tot("prompts", main),
        "session_span_p50_s": pct(durations, .5), "session_span_p90_s": pct(durations, .9),
        "output": {"commits": commits, "prs": prs,
                   "sessions_with_pr": sum(1 for r in main if r["prs"]),
                   "sessions_with_commit": sum(1 for r in main if r["commits"])},
        "quality": {"tool_calls": calls, "tool_errors": sum(errors.values()),
                    "tool_error_pct": round(100 * sum(errors.values()) / calls, 1) if calls else None,
                    "errors_by_class": dict(sorted(errors.items(), key=lambda x: -x[1])),
                    "edits": tot("edits"), "edit_errors": tot("edit_errors"),
                    "edit_error_pct": round(100 * tot("edit_errors") / tot("edits"), 1) if tot("edits") else None},
        "steering": {"interrupts": tot("interrupts", main), "rejections": tot("rejections"),
                     "sessions_interrupted": sum(1 for r in main if r["interrupts"]),
                     "compactions": tot("compactions"), "auto_compactions": tot("auto_compactions"),
                     "sessions_compacted": sum(1 for r in main if r["compactions"]),
                     "agents_spawned": tot("agents_spawned")},
        "tokens": {"input_incl_cache_writes": tok_in, "cache_reads": tok_cr, "output": tok_out,
                   "per_pr_input": round(tok_in / prs) if prs else None,
                   "per_pr_output": round(tok_out / prs) if prs else None},
        "cost": {"sessions_with_cost": len(costed), "usd_total_where_known": round(sum(r["cost_usd"] for r in costed), 2),
                 "per_pr_usd": round(sum(r["cost_usd"] for r in costed) / prs, 2) if prs and costed else None},
        "method": ("main sessions and subagent runs from Claude Code transcripts of this repo and its worktrees; "
                   "PRs = distinct PR links sessions recorded (linked, not necessarily opened, there); commits = git commit calls that returned without "
                   "error; tool misuse = calls the harness refused for how they were made (unread file, wrong "
                   "parameters); interrupts = the person stopped a reply; tokens are de-duplicated per message; "
                   "cost is the API-list-price figure Claude Code records (cumulative per session), not what a "
                   "subscription bills, and only where the transcript recorded it."),
    }


def cmd_agents(args):
    root = resolve_root(args.repo)
    files, scope = transcript_files(root, args.days)
    data = effectiveness(files, time.time() - args.days * 86400)
    data.update({"repo": str(main_checkout(root)), "days": args.days, "transcripts": len(files)})
    save_state(root, "agents.json", data)

    def render(d):
        o, q, st, tk = d["output"], d["quality"], d["steering"], d["tokens"]
        n = d["sessions"] or 1
        M = 1_000_000
        L = [f"agent effectiveness: {d['repo']}, last {d['days']} days: {d['sessions']} sessions, "
             f"{d['subagent_runs']} subagent runs, {d['prompts']} prompts",
             f"  session span (first to last activity): p50 {fmt_s(d['session_span_p50_s'])}, p90 {fmt_s(d['session_span_p90_s'])}",
             "output:",
             f"  PRs linked: {o['prs']} from {o['sessions_with_pr']} sessions ({100 * o['sessions_with_pr'] / n:.0f}%); "
             f"commits: {o['commits']} from {o['sessions_with_commit']} sessions",
             "quality:",
             f"  tool calls: {q['tool_calls']}, errors: {q['tool_errors']} ({q['tool_error_pct']}%): "
             + ", ".join(f"{k} {v}" for k, v in q["errors_by_class"].items()),
             f"  edits: {q['edits']}, failed: {q['edit_errors']} ({q['edit_error_pct']}%)",
             "steering and context:",
             f"  interrupts: {st['interrupts']} in {st['sessions_interrupted']} sessions; rejected tool calls or plans: {st['rejections']}",
             f"  compactions: {st['compactions']} ({st['auto_compactions']} automatic) in {st['sessions_compacted']} sessions; "
             f"subagents spawned: {st['agents_spawned']}",
             "tokens:",
             f"  input {tk['input_incl_cache_writes'] / M:.1f}M (incl. cache writes), cache reads {tk['cache_reads'] / M:.1f}M, "
             f"output {tk['output'] / M:.2f}M"
             + (f"; per PR: {tk['per_pr_input'] / M:.2f}M in, {tk['per_pr_output'] / 1000:.0f}k out" if tk["per_pr_input"] else ""),
             f"  recorded cost (API list price): ${d['cost']['usd_total_where_known']} across "
             f"{d['cost']['sessions_with_cost']} sessions that recorded it"
             + (f"; ${d['cost']['per_pr_usd']} per linked PR" if d["cost"]["per_pr_usd"] else ""),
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
    times, codes, tail = [], [], ""
    for i in range(warmup + runs):
        if prepare:
            subprocess.run(prepare, shell=True, cwd=cwd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        t0 = time.perf_counter()
        p = subprocess.run(command, shell=True, cwd=cwd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        dt = time.perf_counter() - t0
        if i >= warmup:
            times.append(dt)
            codes.append(p.returncode)
            if p.returncode != 0:
                tail = "\n".join((p.stderr or "").strip().splitlines()[-5:])
    return times, codes, tail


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
    times, codes, tail = run_bench(command, cwd, args.runs, args.warmup, args.prepare)
    sha, dirty = git_state(root)
    rec = {
        "name": args.name, "command": command, "prepare": args.prepare, "cwd": cwd, "sha": sha, "dirty": dirty,
        "host": socket.gethostname(), "os": f"{platform.system()} {platform.release()} {platform.machine()}",
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "warmup": args.warmup,
        "runs_s": [round(t, 3) for t in times], "exit_codes": codes,
        "median_s": round(statistics.median(times), 3), "p90_s": round(pct(times, .9), 3),
        "min_s": round(min(times), 3), "max_s": round(max(times), 3),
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
             + (" (dirty tree)" if r["dirty"] else "")]
        if any(r["exit_codes"]):
            L.append(f"exit codes: {r['exit_codes']} — a failing command's timing isn't a valid baseline")
            if d["stderr_tail"]:
                L.append("stderr (last lines):\n  " + d["stderr_tail"].replace("\n", "\n  "))
        cc = d["compare"]
        if cc and cc["delta_pct"] is not None:
            L.append(f"vs baseline ({cc['baseline']['at'][:10]}, {cc['baseline']['sha']}): "
                     f"{fmt_s(cc['baseline']['median_s'])} → {fmt_s(r['median_s'])} ({cc['delta_pct']:+.1f}%)")
        L.append(f"ledger: {bench_ledger(root)}" if not args.dry_run else "dry run: not recorded")
        return "\n".join(L)

    emit(data, args.json, render)


# ---------------------------------------------------------------- ci / pr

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
    save_state(root, "ci.json", data)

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


def pr_summary(prs):
    rows = []
    for p in prs:
        author = p.get("author") or {}
        if author.get("is_bot") or str(author.get("login", "")).endswith("[bot]"):
            continue
        c, m = parse_ts(p.get("createdAt")), parse_ts(p.get("mergedAt"))
        if not (c and m):
            continue
        reviews = sorted(t for t in (parse_ts(r.get("submittedAt")) for r in p.get("reviews") or []
                                     if (r.get("author") or {}).get("login") != author.get("login")) if t)
        first = reviews[0] if reviews else None
        rows.append({"lead": m - c, "to_review": (first - c) if first else None,
                     "review_to_merge": (m - first) if first else None,
                     "size": (p.get("additions") or 0) + (p.get("deletions") or 0)})
    def col(k):
        return [r[k] for r in rows if r[k] is not None]
    return {
        "merged": len(rows),
        "no_github_review": sum(1 for r in rows if r["to_review"] is None),
        "lead_p50_s": pct(col("lead"), .5), "lead_p90_s": pct(col("lead"), .9),
        "to_first_review_p50_s": pct(col("to_review"), .5), "to_first_review_p90_s": pct(col("to_review"), .9),
        "review_to_merge_p50_s": pct(col("review_to_merge"), .5),
        "size_p50_lines": pct(col("size"), .5), "size_p90_lines": pct(col("size"), .9),
    }


def cmd_pr(args):
    root = resolve_root(args.repo_path)
    slug = args.repo or github_slug(root)
    if not slug:
        sys.exit("pr: no GitHub remote; pass --repo owner/name")
    since = (datetime.now(timezone.utc) - timedelta(days=args.days)).strftime("%Y-%m-%d")
    prs = gh_json(["pr", "list", "-R", slug, "--state", "merged", "--search", f"merged:>={since}", "-L",
                   str(args.limit), "--json", "number,createdAt,mergedAt,reviews,author,additions,deletions"], 300)
    data = {"repo": slug, "days": args.days, "fetched": len(prs), "limit_hit": len(prs) >= args.limit,
            **pr_summary(prs),
            "method": "human-authored merged PRs; lead = created → merged (PR lead time, not commit → prod); "
                      "first review = first review by someone other than the author"}
    save_state(root, "pr.json", data)

    def render(d):
        return "\n".join([
            f"PRs: {d['repo']}, merged in the last {d['days']} days: {d['merged']}"
            + (" (limit hit: raise --limit)" if d["limit_hit"] else ""),
            f"  lead time (open → merge):  p50 {fmt_s(d['lead_p50_s'])}, p90 {fmt_s(d['lead_p90_s'])}",
            f"  open → first review:       p50 {fmt_s(d['to_first_review_p50_s'])}, p90 {fmt_s(d['to_first_review_p90_s'])}",
            f"  first review → merge:      p50 {fmt_s(d['review_to_merge_p50_s'])}",
            f"  merged with no GitHub review by someone else: {d['no_github_review']} (review may happen elsewhere, e.g. a CI review gate)",
            f"  size (lines changed):      p50 {d['size_p50_lines']}, p90 {d['size_p90_lines']}",
            f"method: {d['method']}"])

    emit(data, args.json, render)


# ---------------------------------------------------------------- score

def cmd_score(args):
    root = resolve_root(args.repo)
    key_dir = STATE_DIR / repo_key(root)
    fr = load_json(key_dir / "friction.json")
    ci = load_json(key_dir / "ci.json")
    pr = load_json(key_dir / "pr.json")
    ag = load_json(key_dir / "agents.json")
    records = read_ledger(root)
    names = []
    for r in records:
        if r["name"] not in names:
            names.append(r["name"])
    benches = [compare(records, n) for n in names]
    inner, outer = [], []

    def add(lst, metric, value, source, at):
        lst.append({"metric": metric, "value": value, "source": source, "as_of": (at or "")[:10]})

    for c in benches:
        l = c["latest"]
        add(inner, f"bench: {c['name']}", f"{fmt_s(l['median_s'])} median"
            + ("" if c["delta_pct"] is None else f" ({c['delta_pct']:+.1f}% vs baseline)"), "devx bench", l["at"])
    if fr:
        add(inner, "agent Bash wait", f"{fmt_s(fr['bash_wait_s'])} over {fr['days']}d, {fr['sessions']} sessions",
            "devx friction", fr.get("saved_at"))
        for t in fr["tags"][:5]:
            add(inner, f"agent wait: {t['tag']}", f"{fmt_s(t['total_s'])} total, p50 {fmt_s(t['p50_s'])}, n={t['n']}",
                "devx friction", fr.get("saved_at"))
    else:
        add(inner, "agent wait (transcripts)", "missing — run devx.py friction", "-", None)
    if ci:
        tot = sum(w["total_s"] for w in ci["workflows"])
        add(outer, "CI run wall time (sum)", f"{fmt_s(tot)} over {ci['days']}d, {ci['runs_fetched']} runs", "devx ci", ci.get("saved_at"))
        for w in ci["workflows"][:3]:
            add(outer, f"CI: {w['workflow'][:40]}", f"p50 {fmt_s(w['p50_s'])}, fail {w['fail_pct']}%, rerun {w['rerun_pct']}%",
                "devx ci", ci.get("saved_at"))
    else:
        add(outer, "CI", "missing — run devx.py ci", "-", None)
    if pr:
        add(outer, "PR lead time", f"p50 {fmt_s(pr['lead_p50_s'])}, p90 {fmt_s(pr['lead_p90_s'])} ({pr['merged']} PRs)",
            "devx pr", pr.get("saved_at"))
        add(outer, "time to first review", f"p50 {fmt_s(pr['to_first_review_p50_s'])}", "devx pr", pr.get("saved_at"))
    else:
        add(outer, "PR flow", "missing — run devx.py pr", "-", None)
    agents = []
    if ag:
        q, o, st = ag["quality"], ag["output"], ag["steering"]
        add(agents, "sessions → linked PRs", f"{ag['sessions']} → {o['prs']} ({o['sessions_with_pr']} sessions with a PR)",
            "devx agents", ag.get("saved_at"))
        add(agents, "tool error rate", f"{q['tool_error_pct']}% of {q['tool_calls']} calls", "devx agents", ag.get("saved_at"))
        add(agents, "failed edits", f"{q['edit_error_pct']}% of {q['edits']}", "devx agents", ag.get("saved_at"))
        add(agents, "context compactions", f"{st['compactions']} in {st['sessions_compacted']} sessions", "devx agents", ag.get("saved_at"))
        if ag["cost"]["per_pr_usd"]:
            add(agents, "recorded cost per linked PR", f"${ag['cost']['per_pr_usd']} (API list price)", "devx agents", ag.get("saved_at"))
    else:
        add(agents, "agent effectiveness", "missing — run devx.py agents", "-", None)
    data = {"repo": str(main_checkout(root)), "inner_loop": inner, "outer_loop": outer, "agents": agents}

    def render(d):
        return "\n".join([f"scorecard: {d['repo']}", "", "inner loop (edit → feedback):",
                          table([[m["metric"], m["value"], m["source"], m["as_of"]] for m in d["inner_loop"]],
                                ["metric", "value", "source", "as of"]),
                          "", "outer loop (PR → merge):",
                          table([[m["metric"], m["value"], m["source"], m["as_of"]] for m in d["outer_loop"]],
                                ["metric", "value", "source", "as of"]),
                          "", "agent effectiveness:",
                          table([[m["metric"], m["value"], m["source"], m["as_of"]] for m in d["agents"]],
                                ["metric", "value", "source", "as of"])])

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

    p = common(sub.add_parser("friction", help="where agent sessions spent time (transcripts)"))
    p.add_argument("--days", type=int, default=30)
    p.add_argument("--top", type=int, default=20)
    p.set_defaults(fn=cmd_friction)

    p = common(sub.add_parser("agents", help="agent effectiveness: output, errors, steering, tokens (transcripts)"))
    p.add_argument("--days", type=int, default=30)
    p.set_defaults(fn=cmd_agents)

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

    for name, fn, helptext, limit in (("ci", cmd_ci, "GitHub Actions stats (read-only)", None),
                                      ("pr", cmd_pr, "merged-PR flow stats (read-only)", 1000)):
        p = common(sub.add_parser(name, help=helptext), repo=False)
        p.add_argument("--repo", help="owner/name (default: the origin remote)")
        p.add_argument("--repo-path", help="local repo path, for the remote and the state dir")
        p.add_argument("--days", type=int, default=14 if name == "ci" else 30)
        if name == "pr":
            p.add_argument("--limit", type=int, default=limit)
        p.add_argument("--top", type=int, default=15)
        p.set_defaults(fn=fn)

    p = common(sub.add_parser("score", help="scorecard from saved results"))
    p.set_defaults(fn=cmd_score)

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
