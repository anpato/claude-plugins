import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "devx.py"
TMP = tempfile.mkdtemp(prefix="devx-test-")
os.environ["CLAUDE_CONFIG_DIR"] = os.path.join(TMP, "claude")
os.environ["DEVX_STATE_DIR"] = os.path.join(TMP, "state")

spec = importlib.util.spec_from_file_location("devx", SCRIPT)
devx = importlib.util.module_from_spec(spec)
spec.loader.exec_module(devx)


def write(path, text=""):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def make_repo(name):
    root = Path(tempfile.mkdtemp(dir=TMP)) / name
    root.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    return root


def capture(argv):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        devx.main(argv)
    return buf.getvalue()


class Family(unittest.TestCase):
    def test_strips_prefixes_and_keeps_subcommands(self):
        cases = {
            "cd /x && npm run test -- --watch": "npm run test",
            'W=$(git rev-parse --show-toplevel) && cd "$W" && npx jest foo': "npx jest",
            "cd /a/b\nnpm test": "npm test",
            "source ~/.nvm/nvm.sh && nvm use >/dev/null && npm run typecheck": "npm run typecheck",
            "timeout 300 npm --prefix packages/app run test:e2e": "npm run test:e2e",
            "for i in 1 2; do sleep 2; done": "loop (for/while)",
            "python3 - <<EOF\nprint(1)\nEOF": "python3 (inline)",
            "/u/x/acme-base/scripts/stack.sh logs emulators": "scripts/stack.sh logs",
            "gh pr view 12 --json x": "gh pr view",
            "npm ci": "npm ci",
            "time go test -race ./...": "go test",
            "/usr/bin/time -p npm run build": "npm run build",
        }
        for cmd, want in cases.items():
            self.assertEqual(devx.family(cmd), want, cmd)

    def test_compound_command_counts_under_its_heaviest_step(self):
        cases = {
            "gofmt -l cmd pkg && go vet ./... && go test -count=1 ./...": "go test",
            "gofmt -l cmd pkg && go vet ./...": "go vet",
            "git add -A && git commit -m 'x && y' && git push": "git push",
            "cd web && npm run build && cd .. && npx playwright test": "npx playwright",
            "sleep 30; tail -5 out.log": "sleep",              # nothing heavy: the first step
            "echo 'go test && done' ; ls": "echo",               # quoted separators aren't steps
            "X=$(a && b) go build ./... | tail -3": "go build",  # nor ones inside $(...)
            "go test ./... 2>&1 | grep FAIL || true": "go test",
            "python3 - <<EOF\nimport os; os.system('go test')\nEOF": "python3 (inline)",
        }
        for cmd, want in cases.items():
            self.assertEqual(devx.family(cmd), want, cmd)

    def test_tags_see_the_whole_compound_command(self):
        self.assertIn("git commit", devx.tags_for('git add a && git commit -m "x"'))
        self.assertIn("nvm", devx.tags_for("source ~/.nvm/nvm.sh && npm test"))
        self.assertIn("polling", devx.tags_for("until curl -s x; do sleep 2; done"))


class Lsof(unittest.TestCase):
    def test_listen_dedupes_ipv4_and_ipv6(self):
        text = "p101\ncnode\nn*:3301\nn[::1]:3301\np202\ncssh\nn127.0.0.1:4317\n"
        got = devx.parse_lsof_listen(text)
        self.assertEqual([(e["pid"], e["port"], e["command"]) for e in got],
                         [(101, 3301, "node"), (202, 4317, "ssh")])

    def test_cwd(self):
        self.assertEqual(devx.parse_lsof_cwd("p101\nfcwd\nn/work/app\np202\nn/\n"),
                         {101: "/work/app", 202: "/"})


    def test_orphans(self):
        procs = devx.parse_ps("  2974     1 /var/folders/4p/T/aws-local-bin-1/aws-local\n  500   1 /opt/homebrew/bin/postgres\n")
        self.assertEqual(procs[2974], (1, "/var/folders/4p/T/aws-local-bin-1/aws-local"))
        here = str(Path(TMP))
        # A test server whose `go test` died: launchd adopted it. Its directory still exists.
        self.assertIsNotNone(devx.orphan_reason(here, *procs[2974]))
        # A service launchd started from an install path isn't left behind.
        self.assertIsNone(devx.orphan_reason(here, *procs[500]))
        # The same temp binary with its parent alive is a test still running.
        self.assertIsNone(devx.orphan_reason(here, 4242, procs[2974][1]))
        self.assertIsNotNone(devx.orphan_reason("/gone/dir", 4242, "/usr/bin/node"))


class AiAudit(unittest.TestCase):
    def setUp(self):
        write(Path(os.environ["CLAUDE_CONFIG_DIR"]) / "settings.json", json.dumps(
            {"enabledPlugins": {"playwright@official": True, "typescript-lsp@official": True}}))

    def kinds(self, res):
        return {(f["kind"], f["where"]) for f in res["findings"]}

    def test_flags_dead_and_duplicate_config(self):
        root = make_repo("app")
        write(root / "CLAUDE.md", "# app\n@docs/missing.md\nSee [spec](SPEC.md).\n")
        write(root / ".claude/agents/good.md", "---\nname: good\ndescription: does things\n---\nbody\n")
        write(root / ".claude/agents/bad.md", "# Bad agent\nno frontmatter\n")
        write(root / ".claude/hooks/unused.py", "print()\n")
        write(root / ".claude/hooks/test_unused.py", "")
        write(root / ".claude/hooks/wired.sh", "")
        write(root / ".claude/settings.json", json.dumps({"hooks": {
            "Stop": [{"hooks": [{"type": "command", "command": "bash .claude/hooks/wired.sh"}]}],
            "PostToolUse": [{"hooks": [{"type": "command", "command": "\"$CLAUDE_PROJECT_DIR\"/.claude/hooks/gone.sh"}]}],
        }}))
        write(root / ".mcp.json", json.dumps({"mcpServers": {"playwright": {}, "context7": {}}}))
        write(root / "tsconfig.json", "{}")
        write(root / "package.json", "{}")
        k = self.kinds(devx.ai_audit(root, include_global=True))
        self.assertIn(("agent-no-frontmatter", ".claude/agents/bad.md"), k)
        self.assertNotIn(("agent-no-frontmatter", ".claude/agents/good.md"), k)
        self.assertIn(("hook-unwired", ".claude/hooks/unused.py"), k)
        self.assertNotIn(("hook-unwired", ".claude/hooks/test_unused.py"), k)
        self.assertNotIn(("hook-unwired", ".claude/hooks/wired.sh"), k)
        self.assertIn(("hook-missing-script", ".claude/settings.json"), k)
        self.assertIn(("mcp-duplicate", ".mcp.json"), k)
        self.assertIn(("broken-reference", "CLAUDE.md:2"), k)
        self.assertIn(("broken-reference", "CLAUDE.md:3"), k)
        self.assertTrue(any(kind == "global-language-plugin" for kind, _ in k))
        # typescript-lsp is on (globally), so the repo isn't missing it
        self.assertFalse(any(kind == "repo-setup-missing" for kind, _ in k))

    def test_scope_follows_what_git_tracks(self):
        root = make_repo("scoped")
        write(root / "CLAUDE.md", "# scoped\n")
        write(root / ".claude/agents/shared.md", "# committed, no frontmatter\n")
        write(root / ".claude/agents/mine.md", "# untracked, no frontmatter\n")
        write(root / ".claude/settings.local.json", json.dumps({"hooks": {"Stop": [{"hooks": [
            {"type": "command", "command": "bash .claude/hooks/gone.sh"}]}]}}))
        subprocess.run(["git", "-C", str(root), "add", "CLAUDE.md", ".claude/agents/shared.md"], check=True)
        got = {(f["kind"], f["where"]): f["scope"] for f in devx.ai_audit(root, include_global=True)["findings"]}
        self.assertEqual(got[("agent-no-frontmatter", ".claude/agents/shared.md")], "repo")
        self.assertEqual(got[("agent-no-frontmatter", ".claude/agents/mine.md")], "engineer")
        self.assertEqual(got[("hook-missing-script", ".claude/settings.local.json")], "engineer")
        self.assertTrue(all(scope == "engineer" for (kind, _), scope in got.items() if kind == "global-language-plugin"))

    def test_stack_without_its_plugin(self):
        root = make_repo("svc")
        write(root / "go.mod", "module x\n\ngo 1.26\n")
        write(root / "CLAUDE.md", "# svc\n")
        res = devx.ai_audit(root, include_global=False)
        self.assertIn("repo-setup-missing", {f["kind"] for f in res["findings"]})


class Toolchains(unittest.TestCase):
    def test_node_major_pin_and_go_minimum(self):
        root = make_repo("tc")
        write(root / ".nvmrc", "24\n")
        write(root / "go.mod", "module x\n\ngo 1.26.0\n")
        fake = {"node": (0, "v22.23.3\n", ""), "go": (0, "go1.27.4\n", "")}
        real = devx.run
        devx.run = lambda cmd, **kw: fake.get(cmd[0], (127, "", ""))
        try:
            got = {t["tool"]: t["status"] for t in devx.toolchains(root, devx.detect_stack(root))}
        finally:
            devx.run = real
        self.assertEqual(got, {"node": "mismatch", "go": "ok"})


class Layer(unittest.TestCase):
    def test_sibling_base_repo_that_lists_the_repo(self):
        parent = Path(tempfile.mkdtemp(dir=TMP))
        base = parent / "acme-base"
        write(base / "repos.json", json.dumps({"repos": [{"name": "app"}], "services": [{"name": "api", "repo": "app", "port": 3301}]}))
        write(base / "scripts/doctor.sh", "")
        app = parent / "app"
        subprocess.run(["git", "init", "-q", str(app)], check=True)
        other = parent / "other"
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        self.assertEqual(devx.find_layer(app)["path"], str(base))
        self.assertIsNone(devx.find_layer(other))
        self.assertTrue(devx.find_layer(base)["self"])
        self.assertIn(3301, devx.layer_services(base))


class EnvFiles(unittest.TestCase):
    def test_reports_key_names_only(self):
        root = make_repo("envs")
        write(root / "api/.env.example", "A=1\nexport B=2\n# C=3\n")
        write(root / "api/.env", "A=secret-value\n")
        write(root / "web/.env.example", "X=1\n")
        got = {e["example"]: e for e in devx.env_files(root)}
        self.assertEqual(got["api/.env.example"]["missing_keys"], ["B"])
        self.assertIsNone(got["web/.env.example"]["env"])
        self.assertNotIn("secret-value", json.dumps(got))


class Friction(unittest.TestCase):
    def transcript(self, path, records):
        write(path, "\n".join(json.dumps(r) for r in records) + "\n")

    def test_durations_exclusions_retries_denials(self):
        def use(i, ts, name="Bash", **inp):
            return {"type": "assistant", "sessionId": "s1", "timestamp": ts,
                    "message": {"content": [{"type": "tool_use", "id": f"t{i}", "name": name, "input": inp}]}}

        def result(i, ts, error=False, source="config", denial=None):
            r = {"type": "user", "sessionId": "s1", "timestamp": ts,
                 "permissionDecision": {"decision": "reject" if denial else "accept", "source": source},
                 "message": {"content": [{"type": "tool_result", "tool_use_id": f"t{i}", "is_error": error}]}}
            if denial:
                r["toolDenialKind"] = denial
            return r

        recs = [
            use(1, "2026-12-01T10:00:00Z", command="git add a && git commit -m x"),
            result(1, "2026-12-01T10:00:14Z"),
            use(2, "2026-12-01T10:01:00Z", command="npx jest a"),
            result(2, "2026-12-01T10:01:05Z", error=True),
            use(3, "2026-12-01T10:02:00Z", command="npx jest a"),
            result(3, "2026-12-01T10:02:04Z"),
            use(4, "2026-12-01T10:03:00Z", command="rm -rf build"),
            result(4, "2026-12-01T10:05:00Z", source="user_temporary"),
            use(5, "2026-12-01T10:06:00Z", command="npm run dev", run_in_background=True),
            result(5, "2026-12-01T10:06:01Z"),
            use(6, "2026-12-01T10:07:00Z", command="docker run x"),
            result(6, "2026-12-01T10:07:01Z", denial="permission-rule"),
            use(7, "2026-12-01T10:08:00Z", name="AskUserQuestion"),
            result(7, "2026-12-01T10:20:00Z"),
            use(8, "2026-12-01T10:30:00Z", command="sleep 999", timeout=10000),
            result(8, "2026-12-01T10:40:00Z"),
        ]
        path = Path(TMP) / "t.jsonl"
        self.transcript(path, recs)
        got = devx.friction([path], since_ts=0)
        fam = {f["family"]: f for f in got["families"]}
        self.assertEqual(fam["git commit"]["total_s"], 14.0)  # a compound counts under its heaviest step
        self.assertEqual(fam["npx jest"]["n"], 2)
        self.assertEqual(fam["npx jest"]["errors"], 1)
        self.assertEqual(fam["npx jest"]["retries"], 1)
        self.assertNotIn("rm", fam)            # a person approved it: excluded
        self.assertNotIn("npm run dev", fam)   # background
        self.assertEqual(fam["sleep"]["total_s"], 10.0)  # capped at its timeout
        self.assertEqual(fam["sleep"]["clamped"], 1)
        self.assertEqual(got["excluded_human_approved"], 1)
        self.assertEqual(got["denials"], [{"kind": "permission-rule", "what": "docker run", "n": 1}])
        self.assertNotIn("AskUserQuestion", {t["tool"] for t in got["tools"]})
        self.assertEqual({t["tag"] for t in got["tags"]} >= {"git commit", "unit tests"}, True)

    def test_scope_finds_worktree_sessions_by_cwd_encoding(self):
        root = make_repo("myrepo")
        enc = "-" + str(root.resolve()).strip("/").replace("/", "-").replace(".", "-").replace("_", "-")
        self.transcript(Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / enc / "a.jsonl", [{}])
        self.transcript(Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / "-x-orca-myrepo-feat" / "b.jsonl", [{}])
        self.transcript(Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / "-x-myrepository" / "c.jsonl", [{}])
        files, scope = devx.transcript_files(root, days=30)
        names = sorted(f.name for f in files)
        self.assertEqual(names, ["a.jsonl", "b.jsonl"])


def at(minute, second=0, hour=10):
    return f"2026-12-01T{hour:02d}:{minute:02d}:{second:02d}Z"


class Signals(unittest.TestCase):
    """Each signal fires at its threshold and not just under it."""

    def setUp(self):
        self.n = 0

    def call(self, ts, name="Bash", sid="s1", dur=1, error=False, content="", denial=None, **inp):
        self.n += 1
        i = f"t{self.n}"
        end = devx.datetime.fromisoformat(ts.replace("Z", "+00:00")) + devx.timedelta(seconds=dur)
        res = {"type": "user", "sessionId": sid, "timestamp": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
               "message": {"content": [{"type": "tool_result", "tool_use_id": i, "is_error": error, "content": content}]}}
        if denial:
            res["toolDenialKind"] = denial
        return [{"type": "assistant", "sessionId": sid, "timestamp": ts,
                 "message": {"content": [{"type": "tool_use", "id": i, "name": name, "input": inp}]}}, res]

    def hook(self, ts, kind="hook_success", name="PreToolUse:Bash", sid="s1", ms=None,
             command="node ${CLAUDE_PLUGIN_ROOT}/hooks/guard.ts"):
        a = {"type": kind, "hookName": name, "hookEvent": name.split(":")[0], "toolUseID": f"h{ts}"}
        if kind == "hook_blocking_error":
            a["blockingError"] = {"blockingError": "SECRET-PROMPT-TEXT", "command": command}
        else:
            a.update(command=command, stdout="SECRET-STDOUT", stderr="", exitCode=0)
            if ms is not None:
                a["durationMs"] = ms
        return [{"type": "attachment", "sessionId": sid, "timestamp": ts, "attachment": a}]

    def run_friction(self, *groups):
        recs = [r for g in groups for r in g]
        path = Path(tempfile.mkdtemp(dir=TMP)) / "t.jsonl"
        write(path, "\n".join(json.dumps(r) for r in recs) + "\n")
        got = devx.friction([path], since_ts=0)
        return got, {s["signal"]: s for s in got["signals"]}

    def test_hook_cost_without_leaking_output(self):
        got, _ = self.run_friction(self.hook(at(0), ms=1500), self.hook(at(1), ms=500),
                                   self.hook(at(2), kind="hook_blocking_error"),
                                   self.hook(at(3), name="Stop", command="bash ~/.claude/hooks/stop.sh", ms=100))
        h = {(x["hook"], x["script"]): x for x in got["hooks"]}
        guard = h[("PreToolUse:Bash", "guard.ts")]
        self.assertEqual((guard["n"], guard["total_s"], guard["blocks"]), (3, 2.0, 1))
        self.assertEqual(h[("Stop", "stop.sh")]["n"], 1)
        self.assertNotIn("SECRET", json.dumps(got))

    def test_friction_burst_needs_three_blocks_within_five_minutes(self):
        blocks = lambda *mins: [self.hook(at(m), kind="hook_blocking_error") for m in mins]
        _, sig = self.run_friction(*blocks(0, 2, 5))
        self.assertEqual((sig["friction burst"]["count"], sig["friction burst"]["sessions"]), (1, 1))
        self.assertIn("guard.ts", sig["friction burst"]["detail"])
        _, sig = self.run_friction(*blocks(0, 3, 6))
        self.assertEqual(sig["friction burst"]["count"], 0)

    def test_automatic_denials_count_as_blocks_but_a_persons_rejection_does_not(self):
        _, sig = self.run_friction(*[self.call(at(m), command="docker run x", denial="permission-rule") for m in (0, 1, 2)])
        self.assertEqual(sig["friction burst"]["count"], 1)
        self.assertEqual(sig["smooth session"]["count"], 0)

    def test_retry_loop(self):
        fails = lambda *mins: [self.call(at(m), command="npx jest a", error=True) for m in mins]
        _, sig = self.run_friction(*fails(0, 4, 9))
        self.assertEqual(sig["retry loop"]["count"], 1)
        self.assertIn("npx jest", sig["retry loop"]["detail"])
        _, sig = self.run_friction(*fails(0, 6, 11))
        self.assertEqual(sig["retry loop"]["count"], 0)

    def test_slow_step_only_for_inner_loop_calls_over_a_minute(self):
        _, sig = self.run_friction(self.call(at(0), command="npx tsc --noEmit", dur=61),
                                   self.call(at(5), command="npx tsc --noEmit", dur=59),
                                   self.call(at(10), command="curl -s x", dur=300))
        self.assertEqual(sig["slow step"]["count"], 1)
        self.assertEqual(sig["slow step"]["detail"], "typecheck 1")

    def test_cold_cache_from_turbo_output(self):
        _, sig = self.run_friction(self.call(at(0), command="npx turbo build", content="Tasks: 10\nCached:    1 cached, 10 total"),
                                   self.call(at(1), command="npx turbo build", content="Cached:    9 cached, 10 total"))
        self.assertEqual(sig["cold cache"]["count"], 1)
        self.assertEqual(sig["cold cache"]["detail"], "of 2 turbo runs")

    def test_polling_context_limit_marathon_and_misuse(self):
        compact = [{"type": "system", "subtype": "compact_boundary", "sessionId": "s1", "timestamp": at(30),
                    "compactMetadata": {"trigger": "auto"}}]
        _, sig = self.run_friction(self.call(at(0), command="for i in 1 2 3; do sleep 5; done", dur=15),
                                   self.call(at(1), name="Edit", error=True, content="<tool_use_error>File has not been read yet"),
                                   compact,
                                   self.call(at(59, hour=12), command="ls"))
        self.assertEqual((sig["polling"]["count"], sig["polling"]["detail"]), (1, "15.0s waiting"))
        self.assertEqual(sig["context limit"]["count"], 1)
        self.assertEqual(sig["marathon session"]["count"], 1)
        self.assertEqual(sig["tool misuse"]["count"], 1)

    def test_smooth_session_needs_twenty_edits_and_no_blocks(self):
        edits = [self.call(at(m), name="Edit") for m in range(20)]
        _, sig = self.run_friction(*edits)
        self.assertEqual(sig["smooth session"]["count"], 1)
        _, sig = self.run_friction(*edits, self.hook(at(30), kind="hook_blocking_error"))
        self.assertEqual(sig["smooth session"]["count"], 0)
        _, sig = self.run_friction(*edits[:19])
        self.assertEqual(sig["smooth session"]["count"], 0)


class ErrorClasses(unittest.TestCase):
    def test_error_classes(self):
        self.assertEqual(devx.error_class("<tool_use_error>File has not been read yet. Read it first"), "tool misuse")
        self.assertEqual(devx.error_class('Key "path" does not exist on { pattern: string }'), "tool misuse")
        self.assertEqual(devx.error_class("The user doesn't want to proceed with this tool use."), "denied")
        self.assertEqual(devx.error_class("TimeoutError: Timeout 15000ms exceeded."), "timeout")
        self.assertEqual(devx.error_class("Exit code 1\nboom"), "command failed")
        self.assertEqual(devx.error_class("PreToolUse:Bash hook error: Docker is only available"), "hook blocked")
        self.assertEqual(devx.error_class("The browser is already running for /x"), "browser tooling")


class Bench(unittest.TestCase):
    def test_ledger_and_compare(self):
        root = make_repo("benchy")
        out1 = capture(["bench", "--repo", str(root), "--runs", "2", "--warmup", "0", "noop", "--", "true"])
        self.assertIn("noop: median", out1)
        capture(["bench", "--repo", str(root), "--runs", "2", "--warmup", "0", "noop", "--", "true"])
        c = json.loads(capture(["bench", "--repo", str(root), "--compare", "noop", "--json"]))
        self.assertEqual(c["runs_recorded"], 2)
        self.assertIsNotNone(c["delta_pct"])
        self.assertEqual(c["baseline"]["command"], "true")
        records = devx.read_ledger(root)
        self.assertEqual(len(records[0]["runs_s"]), 2)

    def test_sha_and_dirty_come_from_cwd(self):
        root = make_repo("benchroot")
        wt = make_repo("benchwt")
        g = ["git", "-C", str(wt), "-c", "user.name=t", "-c", "user.email=t@t"]
        (wt / "edit.txt").write_text("x")
        subprocess.run(g + ["add", "edit.txt"], check=True)
        subprocess.run(g + ["commit", "-q", "-m", "x"], check=True)
        (wt / "edit.txt").write_text("y")  # a tracked change: untracked files don't make a tree dirty
        sha = subprocess.run(["git", "-C", str(wt), "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, check=True).stdout.strip()
        capture(["bench", "--repo", str(root), "--cwd", str(wt), "--runs", "1", "--warmup", "0", "noop", "--", "true"])
        r = devx.read_ledger(root)[0]
        self.assertEqual((r["sha"], r["dirty"]), (sha, True))

    def test_output_size_is_recorded(self):
        root = make_repo("benchout")
        capture(["bench", "--repo", str(root), "--runs", "1", "--warmup", "0", "out", "--", "printf 12345; printf 678 >&2"])
        self.assertEqual(devx.read_ledger(root)[0]["out_bytes"], 8)

    def test_failing_command_is_reported(self):
        root = make_repo("benchfail")
        out = capture(["bench", "--repo", str(root), "--runs", "1", "--warmup", "0", "--dry-run", "bad", "--",
                       "sh", "-c", "echo boom >&2; exit 3"])
        self.assertIn("exit codes: [3]", out)
        self.assertIn("boom", out)
        self.assertEqual(devx.read_ledger(root), [])



def asst(mid, ctx, out=0, blocks=(), thinking=0, sid="s1"):
    return {"type": "assistant", "sessionId": sid,
            "message": {"id": mid, "content": list(blocks),
                        "usage": {"input_tokens": 0, "cache_read_input_tokens": ctx, "cache_creation_input_tokens": 0,
                                  "output_tokens": out, "output_tokens_details": {"thinking_tokens": thinking}}}}


def tool_use(tid, name="Bash", **inp):
    return {"type": "tool_use", "id": tid, "name": name, "input": inp}


def tool_result(tid, text):
    return {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": tid, "content": text}]}}


class Tokens(unittest.TestCase):
    def setUp(self):
        self.root = make_repo("tok")
        write(self.root / "a.py", "x = 1\n")
        self.proj = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / f"p{id(self)}"

    def transcript(self, name, records):
        return write(self.proj / name, "\n".join(json.dumps(r) for r in records) + "\n")

    def calls(self, records):
        return devx.read_calls(self.transcript("t.jsonl", records), self.root)[0]

    def test_usage_is_counted_once_per_message(self):
        # Claude Code writes one record per content block, each with the message's usage.
        calls = self.calls([asst("m1", 1000, 50, [{"type": "text", "text": "a"}]),
                            asst("m1", 1000, 50, [tool_use("t1", command="ls")])])
        self.assertEqual(len(calls), 1)

    def test_growth_is_split_into_output_results_and_the_harness(self):
        calls = self.calls([asst("m1", 1000, 100, [tool_use("t1", command="go test ./...")]),
                            tool_result("t1", "x" * 400),          # 100 tokens
                            asst("m2", 1250, 10)])                 # grew 250
        carried = devx.attribute(calls)
        self.assertAlmostEqual(carried[("agent output", "Bash: go test")], 100)
        self.assertAlmostEqual(carried[("tool output", "Bash: go test")], 100)
        self.assertAlmostEqual(carried[("harness-injected", "")], 50)
        self.assertAlmostEqual(carried[("starting context", "")], 2000)  # read by both calls
        self.assertAlmostEqual(sum(carried.values()), 1000 + 1250)       # equals the context actually sent

    def test_thinking_counts_and_known_additions_never_exceed_growth(self):
        calls = self.calls([asst("m1", 1000, 300, [{"type": "text", "text": "abc"}], thinking=200),
                            asst("m2", 1150, 10)])  # grew 150, less than the 300 output
        carried = devx.attribute(calls)
        self.assertAlmostEqual(carried[("agent output", "thinking")], 100)
        self.assertAlmostEqual(carried[("agent output", "text")], 50)
        self.assertNotIn(("harness-injected", ""), carried)
        self.assertAlmostEqual(sum(carried.values()), 1000 + 1150)

    def test_a_compaction_starts_a_new_base(self):
        calls = self.calls([asst("m1", 1000), asst("m2", 1500),
                            {"type": "system", "subtype": "compact_boundary"},
                            asst("m3", 1200), asst("m4", 1300)])
        carried = devx.attribute(calls)
        self.assertAlmostEqual(carried[("starting context", "")], 1000 * 2 + 1000 * 2)
        self.assertAlmostEqual(carried[("compaction summary", "")], 200 * 2)
        self.assertAlmostEqual(sum(carried.values()), 1000 + 1500 + 1200 + 1300)

    def test_file_reads_are_grouped_by_repo_path(self):
        r = str(self.root)
        same = [("Read", {"file_path": f"{r}/a.py"}),
                ("Bash", {"command": f"cd {r} && sed -n 1,20p a.py"}),
                ("Bash", {"command": f"cat {r}/.claude/worktrees/feat/a.py | head -5"}),
                ("Bash", {"command": "head -n 20 a.py"})]
        for tool, inp in same:
            self.assertEqual(devx.read_path(tool, inp, self.root), "a.py", inp)
        for tool, inp in [("Bash", {"command": f"sed -i '' 's/x/y/' {r}/a.py"}),   # an edit, not a read
                          ("Read", {"file_path": "/etc/hosts"}),                    # outside the repo
                          ("Bash", {"command": "cat BRIEF.md"}),                    # not a file in the repo
                          ("Bash", {"command": f"grep -n x {r}/a.py"})]:
            self.assertIsNone(devx.read_path(tool, inp, self.root), inp)

    def test_a_feature_includes_its_subagents(self):
        main = self.transcript("s1.jsonl", [asst("m1", 1000), asst("m2", 1000),
                                            {"type": "pr-link", "prNumber": 7, "prRepository": "o/r"}])
        sub = self.transcript("s1/subagents/agent-a.jsonl", [asst("a1", 500), asst("a2", 500)])
        other = self.transcript("s2.jsonl", [asst("n1", 300)])
        got = devx.tokens_report([main, sub, other], self.root)
        pf = got["per_feature"]
        self.assertEqual((pf["features"], pf["sessions"], pf["no_pr_sessions"]), (1, 1, 1))
        self.assertEqual(pf["ctx"]["median"], 3000)
        self.assertEqual(pf["calls"]["median"], 4)
        self.assertEqual(pf["sub_pct"]["median"], 33)
        self.assertEqual(got["features"][0]["prs"], ["#7"])

    def session(self, sid, main_ctx, main_edits, agent_ctx, agent_edits, calls=4):
        edit = lambda i: [tool_use(f"e{sid}{i}", "Edit", file_path="a.py")]
        main = [asst(f"{sid}m{i}", main_ctx // calls, 1, edit(i) if i < main_edits else []) for i in range(calls)]
        main.append({"type": "pr-link", "prNumber": 1})
        sub = [asst(f"{sid}a{i}", agent_ctx // calls, 1, edit(100 + i) if i < agent_edits else []) for i in range(calls)]
        return [self.transcript(f"{sid}.jsonl", main), self.transcript(f"{sid}/subagents/agent-x.jsonl", sub)]

    def test_a_coordinator_is_a_session_whose_agents_did_the_work(self):
        got = devx.tokens_report(self.session("c", 4000, 1, 2000, 3) + self.session("w", 4000, 3, 2000, 1), self.root)
        roles = {f["session"]: f for f in got["features"]}
        self.assertTrue(roles["c"]["coordinator"])
        self.assertEqual(roles["c"]["coord_pct"], 67)
        self.assertFalse(roles["w"]["coordinator"])   # agents that only explored or reviewed
        self.assertIsNone(roles["w"]["coord_pct"])
        pf = got["per_feature"]
        self.assertEqual((pf["orchestrated"], pf["coord"]["median"], pf["agents"]["median"]), (1, 4000, 2000))

    def test_heavy_coordination_and_long_session_split_by_role(self):
        def sigs(files, **o):
            old = dict(devx.TOKEN_SIGNALS)
            devx.TOKEN_SIGNALS.update(o)
            try:
                return {x["signal"] for x in devx.tokens_report(files, self.root)["signals"]}
            finally:
                devx.TOKEN_SIGNALS.clear()
                devx.TOKEN_SIGNALS.update(old)
        coordinator = self.session("k", 4000, 1, 2000, 3)
        self.assertIn("heavy coordination", sigs(coordinator))
        self.assertNotIn("heavy coordination", sigs(self.session("j", 2000, 1, 4000, 3)))  # the agents' work dominates
        self.assertNotIn("long session", sigs(coordinator, long_session_calls=3))         # a coordinator isn't one feature
        self.assertIn("long session", sigs(self.session("l", 4000, 3, 2000, 1), long_session_calls=3))

    def test_prs_in_other_repos_are_counted_and_marked(self):
        subprocess.run(["git", "-C", str(self.root), "remote", "add", "origin", "git@github.com:o/r.git"], check=True)
        f = self.transcript("x.jsonl", [asst("m1", 900), {"type": "pr-link", "prNumber": 1, "prRepository": "o/r"},
                                        {"type": "pr-link", "prNumber": 1, "prRepository": "o/deploy"},
                                        {"type": "pr-link", "prNumber": 2, "prRepository": "o/r"}])
        got = devx.tokens_report([f], self.root)
        self.assertEqual((got["per_feature"]["features"], got["per_feature"]["elsewhere"]), (3, 1))
        self.assertEqual(got["per_feature"]["ctx"]["median"], 300)

    def signals(self, records, **overrides):
        old = dict(devx.TOKEN_SIGNALS)
        devx.TOKEN_SIGNALS.update(overrides)
        try:
            got = devx.tokens_report([self.transcript(f"s{len(records)}-{id(records)}.jsonl", records)], self.root)
        finally:
            devx.TOKEN_SIGNALS.clear()
            devx.TOKEN_SIGNALS.update(old)
        return {x["signal"] for x in got["signals"]}

    def test_heavy_output_fires_over_its_threshold(self):
        def recs(chars):
            return [asst("m1", 100, 1, [tool_use("t1", command="go test -v ./...")]), tool_result("t1", "x" * chars),
                    asst("m2", 100 + chars // 4)]
        self.assertIn("heavy output", self.signals(recs(40004)))
        self.assertNotIn("heavy output", self.signals(recs(40000)))

    def test_rereads_fire_at_three(self):
        r = str(self.root)

        def recs(n):
            out = []
            for i in range(n):
                out += [asst(f"m{i}", 100 + i, 1, [tool_use(f"t{i}", "Read", file_path=f"{r}/a.py")]),
                        tool_result(f"t{i}", "x = 1")]
            return out + [asst("end", 200)]
        self.assertIn("re-reads", self.signals(recs(3)))
        self.assertNotIn("re-reads", self.signals(recs(2)))

    def test_big_start_long_session_and_inline_scripts(self):
        self.assertIn("big start", self.signals([asst("m1", 40001)]))
        self.assertNotIn("big start", self.signals([asst("m1", 40000)]))
        pr = {"type": "pr-link", "prNumber": 1}
        long4 = [asst(f"m{i}", 100) for i in range(4)] + [pr]
        self.assertIn("long session", self.signals(long4, long_session_calls=3))
        self.assertNotIn("long session", self.signals(long4[1:], long_session_calls=3))
        script = [asst(f"m{i}", 100 + i, 5, [tool_use(f"t{i}", command="python3 - <<EOF\nprint(1)\nEOF")])
                  for i in range(3)] + [asst("end", 200)]
        self.assertIn("inline scripts", self.signals(script, inline_scripts=3))
        self.assertNotIn("inline scripts", self.signals(script[1:], inline_scripts=3))

    def test_long_instructions_counts_the_repo_files_that_always_load(self):
        write(self.root / "CLAUDE.md", "@AGENTS.md\n")
        write(self.root / "AGENTS.md", "x" * 16004)
        write(self.root / ".claude" / "rules" / "scoped.md", "---\npaths: ['web/**']\n---\n" + "y" * 40000)
        files = {Path(i["file"]).name: i for i in devx.instruction_files(self.root)}
        self.assertEqual(files["AGENTS.md"]["scope"], devx.REPO)
        self.assertTrue(files["scoped.md"]["note"].startswith("loads only"))
        self.assertIn("long instructions", self.signals([asst("m1", 100)]))
        write(self.root / "AGENTS.md", "x" * 15980)  # 3,995 + CLAUDE.md's 3: under 4,000
        self.assertNotIn("long instructions", self.signals([asst("m1", 100)]))

    def test_no_prompt_output_or_hook_text_in_the_report(self):
        secret = "SECRET-PROMPT-TEXT"
        recs = [{"type": "user", "message": {"role": "user", "content": f"please {secret}"}},
                asst("m1", 100, 5, [{"type": "text", "text": f"reply {secret}"},
                                    tool_use("t1", command=f"echo {secret}")]),
                tool_result("t1", f"out {secret}"),
                {"type": "attachment", "attachment": {"type": "hook_success", "stdout": secret, "command": secret}},
                asst("m2", 300)]
        got = devx.tokens_report([self.transcript("leak.jsonl", recs)], self.root)
        self.assertNotIn(secret, json.dumps(got))


class Ci(unittest.TestCase):
    def test_ci_summary(self):
        runs = [
            {"workflowName": "ci", "status": "completed", "conclusion": "success", "attempt": 1,
             "createdAt": "2026-12-01T10:00:00Z", "startedAt": "2026-12-01T10:01:00Z", "updatedAt": "2026-12-01T10:11:00Z"},
            {"workflowName": "ci", "status": "completed", "conclusion": "failure", "attempt": 2,
             "createdAt": "2026-12-01T11:00:00Z", "startedAt": "2026-12-01T11:00:30Z", "updatedAt": "2026-12-01T11:20:30Z"},
            {"workflowName": "ci", "status": "in_progress", "conclusion": "", "attempt": 1},
            {"workflowName": "ci", "status": "completed", "conclusion": "success", "attempt": 1,
             "startedAt": "2026-12-01T10:00:00Z", "updatedAt": "2026-12-03T10:00:00Z"},
        ]
        w = devx.ci_summary(runs)[0]
        self.assertEqual((w["runs"], w["fail_pct"], w["rerun_pct"]), (3, 33.3, 33.3))
        self.assertEqual(w["total_s"], 1800)   # the 48 h updatedAt artifact is excluded
        self.assertEqual(w["outliers"], 1)


class Hook(unittest.TestCase):
    def run_hook(self, cwd):
        p = subprocess.run([sys.executable, "-I", str(SCRIPT), "check", "--hook"], input=json.dumps({"cwd": str(cwd)}),
                           capture_output=True, text=True, env=dict(os.environ), timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def test_silent_when_clean(self):
        root = make_repo("clean")
        write(root / "CLAUDE.md", "# clean\n")
        self.assertEqual(self.run_hook(root), "")

    def test_reports_dead_agent(self):
        root = make_repo("dirty")
        write(root / "CLAUDE.md", "# dirty\n")
        write(root / ".claude/agents/bad.md", "# no frontmatter\n")
        out = json.loads(self.run_hook(root))
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertIn("[your setup] agent-no-frontmatter", ctx)  # untracked file: personal, not the repo's

    def test_silent_outside_a_repo(self):
        self.assertEqual(self.run_hook(Path(tempfile.mkdtemp(dir=TMP))), "")


if __name__ == "__main__":
    unittest.main()
