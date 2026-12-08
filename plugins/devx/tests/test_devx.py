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
            "/u/x/sentia-base/scripts/stack.sh logs emulators": "scripts/stack.sh logs",
            "gh pr view 12 --json x": "gh pr view",
            "npm ci": "npm ci",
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
        self.assertEqual(fam["git add"]["total_s"], 14.0)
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


class Agents(unittest.TestCase):
    def test_error_classes(self):
        self.assertEqual(devx.error_class("<tool_use_error>File has not been read yet. Read it first"), "tool misuse")
        self.assertEqual(devx.error_class('Key "path" does not exist on { pattern: string }'), "tool misuse")
        self.assertEqual(devx.error_class("The user doesn't want to proceed with this tool use."), "denied")
        self.assertEqual(devx.error_class("TimeoutError: Timeout 15000ms exceeded."), "timeout")
        self.assertEqual(devx.error_class("Exit code 1\nboom"), "command failed")
        self.assertEqual(devx.error_class("PreToolUse:Bash hook error: Docker is only available"), "hook blocked")
        self.assertEqual(devx.error_class("The browser is already running for /x"), "browser tooling")

    def test_effectiveness_counts(self):
        def a(mid, ts, *blocks, usage=None):
            return {"type": "assistant", "timestamp": ts, "message": {"id": mid, "usage": usage, "content": list(blocks)}}

        def u(ts, *blocks, text=None):
            return {"type": "user", "timestamp": ts, "message": {"content": text if text is not None else list(blocks)}}

        tu = lambda i, name, **inp: {"type": "tool_use", "id": i, "name": name, "input": inp}
        tr = lambda i, err=False, content="": {"type": "tool_result", "tool_use_id": i, "is_error": err, "content": content}
        usage = {"input_tokens": 10, "cache_creation_input_tokens": 90, "cache_read_input_tokens": 1000, "output_tokens": 50}
        recs = [
            u("2026-12-01T10:00:00Z", text="fix the bug"),
            a("m1", "2026-12-01T10:00:05Z", tu("e1", "Edit"), usage=usage),
            a("m1", "2026-12-01T10:00:05Z", tu("e2", "Edit"), usage=usage),  # same message: usage counted once
            u("2026-12-01T10:00:06Z", tr("e1", True, "<tool_use_error>File has not been read yet</tool_use_error>"), tr("e2")),
            a("m2", "2026-12-01T10:01:00Z", tu("b1", "Bash", command="git add -A && git commit -m x"), usage=usage),
            u("2026-12-01T10:01:10Z", tr("b1")),
            u("2026-12-01T10:02:00Z", {"type": "text", "text": "[Request interrupted by user]"}),
            {"type": "system", "subtype": "compact_boundary", "timestamp": "2026-12-01T10:03:00Z", "compactMetadata": {"trigger": "auto"}},
            {"type": "pr-link", "timestamp": "2026-12-01T10:04:00Z", "prUrl": "https://github.com/o/r/pull/1"},
            {"type": "pr-link", "timestamp": "2026-12-01T10:05:00Z", "prUrl": "https://github.com/o/r/pull/1"},
            {"type": "cost-state", "timestamp": "2026-12-01T10:04:00Z", "totalCostUSD": 1.5},
            {"type": "cost-state", "timestamp": "2026-12-01T10:06:00Z", "totalCostUSD": 2.5},
        ]
        path = Path(TMP) / "eff.jsonl"
        write(path, "\n".join(json.dumps(r) for r in recs) + "\n")
        d = devx.effectiveness([path], since_ts=0)
        self.assertEqual((d["sessions"], d["prompts"]), (1, 1))
        self.assertEqual(d["output"], {"commits": 1, "prs": 1, "sessions_with_pr": 1, "sessions_with_commit": 1})
        self.assertEqual(d["quality"]["edits"], 2)
        self.assertEqual(d["quality"]["edit_errors"], 1)
        self.assertEqual(d["quality"]["errors_by_class"], {"tool misuse": 1})
        self.assertEqual(d["steering"]["interrupts"], 1)
        self.assertEqual((d["steering"]["compactions"], d["steering"]["auto_compactions"]), (1, 1))
        self.assertEqual(d["tokens"]["input_incl_cache_writes"], 200)   # m1 once + m2
        self.assertEqual(d["tokens"]["output"], 100)
        self.assertEqual(d["cost"]["usd_total_where_known"], 2.5)       # cumulative: the max, not the sum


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

    def test_failing_command_is_reported(self):
        root = make_repo("benchfail")
        out = capture(["bench", "--repo", str(root), "--runs", "1", "--warmup", "0", "--dry-run", "bad", "--",
                       "sh", "-c", "echo boom >&2; exit 3"])
        self.assertIn("exit codes: [3]", out)
        self.assertIn("boom", out)
        self.assertEqual(devx.read_ledger(root), [])


class Outer(unittest.TestCase):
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

    def test_pr_summary_ignores_bots_and_self_reviews(self):
        prs = [
            {"createdAt": "2026-12-01T10:00:00Z", "mergedAt": "2026-12-01T14:00:00Z", "author": {"login": "a"},
             "additions": 10, "deletions": 5,
             "reviews": [{"author": {"login": "a"}, "submittedAt": "2026-12-01T10:30:00Z"},
                         {"author": {"login": "b"}, "submittedAt": "2026-12-01T12:00:00Z"}]},
            {"createdAt": "2026-12-01T10:00:00Z", "mergedAt": "2026-12-01T10:05:00Z",
             "author": {"login": "dependabot[bot]"}, "reviews": []},
        ]
        s = devx.pr_summary(prs)
        self.assertEqual(s["merged"], 1)
        self.assertEqual(s["to_first_review_p50_s"], 7200)
        self.assertEqual(s["lead_p50_s"], 14400)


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
