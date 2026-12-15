"""`agent-sbx.sh` asks the operator before mounting a path outside the project.

`.sbx/config.toml` sits in the project, which the agent can write, so a `mounts`
entry in it is a request rather than a grant. A path under the project is
already the workspace and needs nothing; one outside it is mounted only after
the operator has approved it once, and the approval is recorded beside the relay
secrets, which the sandbox never sees.
"""
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "agent-sbx.sh"


class MountsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = pathlib.Path(self.tmp.name)
        self.base = base
        self.home = base / "home"
        self.project = self.home / "git" / "project"
        self.project.mkdir(parents=True)
        (self.home / "data").mkdir()
        self.config = base / "config"

        # `agent-sbx.sh` refuses to run against an empty read-only view.
        view = self.config / "agent-sbx" / "junie_ro" / "_junie"
        view.mkdir(parents=True)
        (view / "AGENTS.md").write_text("stub\n")

        bindir = base / "bin"
        bindir.mkdir()
        stub = bindir / "sbx"
        stub.write_text('#!/bin/sh\nprintf \'%s\\n\' "$@" > "$SBX_ARGV"\n')
        stub.chmod(0o755)

        self.argv = base / "argv"
        self.env = {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.config),
            "PATH": "%s:/usr/bin:/bin" % bindir,
            "SBX_ARGV": str(self.argv),
            "AGENT_SBX_UV": "0",
            "AGENT_SBX_PNPM": "0",
        }
        (self.project / ".sbx").mkdir()

    def run_with(self, mounts, approve=None):
        entry = ", ".join('"%s"' % mount for mount in mounts)
        (self.project / ".sbx" / "config.toml").write_text("mounts = [%s]\n" % entry)
        env = dict(self.env)
        if approve is not None:
            env["AGENT_SBX_APPROVE_MOUNTS"] = approve
        return subprocess.run(
            ["bash", str(SCRIPT)],
            cwd=self.project,
            env=env,
            capture_output=True,
            text=True,
        )

    def passed_mounts(self):
        return self.argv.read_text().splitlines()

    def approvals(self):
        record = self.config / "agent-sbx" / "mount-approvals"
        files = list(record.glob("*.json"))
        self.assertEqual(1, len(files))
        return record, files[0]

    def test_a_path_under_the_project_needs_no_approval(self):
        (self.project / "vendor").mkdir()
        done = self.run_with(["vendor:ro"])
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertIn("%s:ro" % (self.project / "vendor"), self.passed_mounts())

    def test_a_path_outside_the_project_is_refused_at_first(self):
        done = self.run_with(["~/data"])
        self.assertNotEqual(0, done.returncode)
        self.assertIn("not approved", done.stderr)
        self.assertIn("AGENT_SBX_APPROVE_MOUNTS=%s" % (self.home / "data"), done.stderr)
        self.assertFalse(self.argv.exists())

    def test_approval_mounts_the_path_and_is_recorded(self):
        done = self.run_with(["~/data"], approve=str(self.home / "data"))
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertIn(str(self.home / "data"), self.passed_mounts())
        directory, record = self.approvals()
        self.assertEqual(0o700, directory.stat().st_mode & 0o777)
        self.assertEqual(0o600, record.stat().st_mode & 0o777)
        self.assertEqual([str(self.home / "data")], json.loads(record.read_text())["mounts"])

    def test_a_recorded_approval_outlives_the_run_that_made_it(self):
        first = self.run_with(["~/data"], approve=str(self.home / "data"))
        self.assertEqual(0, first.returncode, first.stderr)
        self.argv.unlink()
        second = self.run_with(["~/data"])
        self.assertEqual(0, second.returncode, second.stderr)
        self.assertIn(str(self.home / "data"), self.passed_mounts())

    def test_an_approval_belongs_to_one_project(self):
        self.assertEqual(0, self.run_with(["~/data"], approve=str(self.home / "data")).returncode)
        other = self.home / "git" / "other"
        (other / ".sbx").mkdir(parents=True)
        (other / ".sbx" / "config.toml").write_text('mounts = ["%s"]\n' % (self.home / "data"))
        done = subprocess.run(
            ["bash", str(SCRIPT)], cwd=other, env=self.env, capture_output=True, text=True
        )
        self.assertNotEqual(0, done.returncode)
        self.assertIn("not approved", done.stderr)

    def test_a_path_outside_the_home_can_be_approved(self):
        shared = self.base / "srv" / "datasets"
        shared.mkdir(parents=True)
        done = self.run_with([str(shared)], approve=str(shared))
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertIn(str(shared), self.passed_mounts())

    def test_the_host_root_is_refused_because_it_holds_the_relay_secrets(self):
        done = self.run_with(["/"], approve="/")
        self.assertNotEqual(0, done.returncode)
        self.assertIn("relay secrets", done.stderr)
        self.assertFalse(self.argv.exists())

    def test_a_symlink_out_of_the_project_is_judged_by_its_target(self):
        (self.project / "escape").symlink_to("/etc")
        done = self.run_with(["escape"])
        self.assertNotEqual(0, done.returncode)
        self.assertIn("not approved", done.stderr)
        self.assertFalse(self.argv.exists())

    def test_a_mounted_symlink_passes_its_canonical_target(self):
        target = self.project / "real-dir"
        target.mkdir()
        (self.project / "link-dir").symlink_to(target)
        done = self.run_with(["link-dir"])
        self.assertEqual(0, done.returncode, done.stderr)
        args = self.argv.read_text().splitlines()
        self.assertIn(str(target.resolve()), args)
        self.assertNotIn(str(self.project / "link-dir"), args)

    def test_relay_secrets_is_refused_even_when_approved(self):
        secrets = self.config / "agent-sbx" / "relay-secrets"
        secrets.mkdir()
        done = self.run_with([str(secrets)], approve=str(secrets))
        self.assertNotEqual(0, done.returncode)
        self.assertIn("relay secrets", done.stderr)
        self.assertFalse(self.argv.exists())

    def test_a_directory_holding_relay_secrets_is_refused_even_when_approved(self):
        secrets = self.config / "agent-sbx" / "relay-secrets"
        secrets.mkdir()
        parent = secrets.parent
        done = self.run_with([str(parent)], approve=str(parent))
        self.assertNotEqual(0, done.returncode)
        self.assertIn("relay secrets", done.stderr)
        self.assertFalse(self.argv.exists())

class OverlayTest(unittest.TestCase):
    """A cache tree with no overlay is mounted read-only, never read-write.

    `fuse-overlayfs` can exit 0 and mount nothing, leaving the merged path as the
    host's own cache directory: a sandbox write then lands in the host's
    `~/.cache`, which is the one thing the overlay exists to prevent.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = pathlib.Path(self.tmp.name)
        self.base = base
        self.home = base / "home"
        self.project = self.home / "git" / "project"
        self.project.mkdir(parents=True)
        self.config = base / "config"
        view = self.config / "agent-sbx" / "junie_ro" / "_junie"
        view.mkdir(parents=True)
        (view / "AGENTS.md").write_text("stub\n")

        # The host cache trees the overlays lower onto.
        (self.home / ".cache" / "uv").mkdir(parents=True)
        (self.home / ".local" / "share" / "uv" / "tools").mkdir(parents=True)

        self.bindir = base / "bin"
        self.bindir.mkdir()
        (self.bindir / "sbx").write_text(
            '#!/bin/sh\nprintf \'%s\\n\' "$@" > "$SBX_ARGV"\n')
        (self.bindir / "sbx").chmod(0o755)
        self.argv = base / "argv"
        self.env = {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.config),
            "PATH": "%s:/usr/bin:/bin" % self.bindir,
            "SBX_ARGV": str(self.argv),
            "AGENT_SBX_UV": "1",
            "AGENT_SBX_PNPM": "0",
        }
        (self.project / ".sbx").mkdir()

    def run_script(self):
        return subprocess.run(
            ["bash", str(SCRIPT)], cwd=self.project, env=self.env,
            capture_output=True, text=True)

    def merged_entries(self):
        """The argv entries mounting a merged tree, which are bare paths.

        The `--env` lines name the same paths, so only an entry with no `=` in it
        is a mount.
        """
        return [line for line in self.argv.read_text().splitlines()
                if "%soverlays%s" % (os.sep, os.sep) in line
                and "=" not in line]

    def test_a_fuse_overlayfs_that_mounts_nothing_makes_the_mount_read_only(self):
        # Exits 0 without mounting, which is the silent failure the check is for.
        stub = self.bindir / "fuse-overlayfs"
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o755)
        done = self.run_script()
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertIn("mounted read-only", done.stderr)
        self.assertIn("fuse-overlayfs", done.stderr)
        entries = self.merged_entries()
        self.assertTrue(entries, "the merged trees are still mounted")
        for entry in entries:
            self.assertTrue(entry.endswith(":ro"), entry)

    def test_a_missing_upper_directory_makes_the_mount_read_only(self):
        stub = self.bindir / "fuse-overlayfs"
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o755)
        # An upper directory the check cannot find is one no overlay used.
        env = dict(self.env)
        done = subprocess.run(
            ["bash", str(SCRIPT)], cwd=self.project, env=env,
            capture_output=True, text=True)
        self.assertEqual(0, done.returncode, done.stderr)
        entries = self.merged_entries()
        self.assertTrue(entries)
        for entry in entries:
            self.assertEqual(":ro", entry[-3:], entry)

    def test_no_overlay_tooling_at_all_makes_the_mount_read_only(self):
        # Neither fuse-overlayfs nor passwordless sudo: the script says so and
        # still mounts each tree read-only.
        sudo = self.bindir / "sudo"
        sudo.write_text("#!/bin/sh\nexit 1\n")
        sudo.chmod(0o755)
        clean_bin = self.base / "clean-bin"
        clean_bin.mkdir()
        seen_dirs = set()
        for directory in ("/usr/bin", "/bin"):
            real = os.path.realpath(directory)
            if real in seen_dirs or not os.path.isdir(real):
                continue
            seen_dirs.add(real)
            for entry in os.scandir(real):
                if entry.name in ("fuse-overlayfs", "sudo"):
                    continue
                dst = clean_bin / entry.name
                if not dst.exists() and not dst.is_symlink():
                    dst.symlink_to(entry.path)
        env = dict(self.env)
        env["PATH"] = "%s:%s" % (self.bindir, clean_bin)
        self.assertIsNone(shutil.which("fuse-overlayfs", path=env["PATH"]))
        done = subprocess.run(
            ["bash", str(SCRIPT)], cwd=self.project, env=env,
            capture_output=True, text=True)
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertIn("cannot overlay", done.stderr)
        for entry in self.merged_entries():
            self.assertTrue(entry.endswith(":ro"), entry)

class SessionViewTest(unittest.TestCase):
    """The sandbox sees this project's sessions, not every project's.

    `~/.junie` holds every project's transcripts, so linking all of them leaks
    another project's history into a sandbox that holds one project. `index.jsonl`
    maps a session to the project that recorded it, and only this project's are
    linked.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = pathlib.Path(self.tmp.name)
        self.base = base
        self.home = base / "home"
        self.project = self.home / "git" / "project"
        self.project.mkdir(parents=True)
        self.other = self.home / "git" / "other"
        self.other.mkdir(parents=True)
        self.config = base / "config"
        view = self.config / "agent-sbx" / "junie_ro" / "_junie"
        (view / "sessions").mkdir(parents=True)
        (view / "AGENTS.md").write_text("stub\n")
        for name in ("mine", "theirs", "unindexed"):
            (view / "sessions" / ("session-%s" % name)).mkdir()
        (view / "sessions" / "index.jsonl").write_text(
            json.dumps({"sessionId": "session-mine",
                        "projectDir": str(self.project)}) + "\n"
            + json.dumps({"sessionId": "session-theirs",
                          "projectDir": str(self.other)}) + "\n")

        bindir = base / "bin"
        bindir.mkdir()
        (bindir / "sbx").write_text(
            '#!/bin/sh\nprintf \'%s\\n\' "$@" > "$SBX_ARGV"\n')
        (bindir / "sbx").chmod(0o755)
        self.argv = base / "argv"
        self.env = {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.config),
            "PATH": "%s:/usr/bin:/bin" % bindir,
            "SBX_ARGV": str(self.argv),
            "AGENT_SBX_UV": "0",
            "AGENT_SBX_PNPM": "0",
        }
        (self.project / ".sbx").mkdir()

    def run_script(self):
        return subprocess.run(
            ["bash", str(SCRIPT)], cwd=self.project, env=self.env,
            capture_output=True, text=True)

    def home_sessions(self):
        home = (self.config / "agent-sbx" / "sbx-state").glob("*/_junie/sessions")
        found = set()
        for directory in home:
            for entry in directory.iterdir():
                found.add(entry.name)
        return found

    def test_only_this_projects_session_is_linked(self):
        done = self.run_script()
        self.assertEqual(0, done.returncode, done.stderr)
        linked = self.home_sessions()
        self.assertIn("session-mine", linked)
        self.assertNotIn("session-theirs", linked)
        self.assertNotIn("session-unindexed", linked)

    def test_another_projects_transcript_is_not_reachable(self):
        self.assertEqual(0, self.run_script().returncode)
        for directory in (self.config / "agent-sbx" / "sbx-state").glob("*/_junie/sessions"):
            self.assertFalse((directory / "session-theirs").exists())
        args = self.argv.read_text().splitlines()
        view = self.config / "agent-sbx" / "junie_ro" / "_junie"
        self.assertNotIn("%s:ro" % view, args)
        self.assertIn("%s:ro" % (view / "AGENTS.md"), args)
        self.assertIn("%s:ro" % (view / "sessions" / "session-mine"), args)
        self.assertNotIn("%s:ro" % (view / "sessions" / "session-theirs"), args)
        self.assertNotIn("%s:ro" % (view / "sessions" / "session-unindexed"), args)


class OverlayInForceTest(unittest.TestCase):
    """The overlay check accepts a real overlay and rejects everything else.

    It guards a mount decision, so a false positive hands out a writable path over
    the lower tree, and a false negative costs a working host its cache reuse.
    """

    SCRIPT_TEXT = SCRIPT.read_text()

    def run_check(self, merged, base_upper_exists=True, mountinfo=None):
        """Call `overlay_in_force` with `mountinfo` standing in for the real one."""
        import subprocess

        helper = "overlay_in_force() {" + self.SCRIPT_TEXT.split("overlay_in_force() {", 1)[1].split(
            "\n}\n", 1)[0] + "\n}"
        # Point the function at a fixture mountinfo instead of /proc/self/mountinfo.
        helper = helper.replace("/proc/self/mountinfo", str(self.mountinfo_path))
        base = self.base
        if not base_upper_exists:
            os.rmdir(base / "upper")
        script = "%s\noverlay_in_force %s %s\n" % (helper, base, merged)
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True).returncode

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = pathlib.Path(self.tmp.name) / "overlays" / "ms-playwright"
        for name in ("upper", "work", "merged"):
            (self.base / name).mkdir(parents=True)
        self.mountinfo_path = pathlib.Path(self.tmp.name) / "mountinfo"
        self.mountinfo_path.write_text("")

    def entry(self, target, options, fstype="overlay"):
        """One mountinfo line, as the kernel writes it.

        `fuse-overlayfs` fills the two fields after the separator differently --
        `fuse.fuse-overlayfs` and `none` -- and its options are not in the line.
        """
        return "76 112 0:63 / %s rw,relatime - %s %s rw,%s\n" % (
            target, fstype, "none" if fstype.startswith("fuse") else fstype, options)

    def test_a_real_overlay_using_this_upper_is_in_force(self):
        merged = str(self.base / "merged")
        options = "lowerdir=/l,upperdir=%s,workdir=%s" % (self.base / "upper", self.base / "work")
        self.mountinfo_path.write_text(self.entry(merged, options))
        self.assertEqual(0, self.run_check(merged))

    def test_a_trailing_separator_still_matches(self):
        # mountinfo names the mount point without one, so the check strips it.
        merged = str(self.base / "merged")
        options = "lowerdir=/l,upperdir=%s,workdir=%s" % (self.base / "upper", self.base / "work")
        self.mountinfo_path.write_text(self.entry(merged, options))
        self.assertEqual(0, self.run_check(merged + "/"))

    def test_no_mount_at_all_is_not_in_force(self):
        self.mountinfo_path.write_text("")
        self.assertNotEqual(0, self.run_check(str(self.base / "merged")))

    def test_an_overlay_over_another_upper_is_not_in_force(self):
        merged = str(self.base / "merged")
        self.mountinfo_path.write_text(self.entry(merged, "lowerdir=/l,upperdir=/elsewhere,workdir=/w"))
        self.assertNotEqual(0, self.run_check(merged))

    def test_a_fuse_overlayfs_mount_is_in_force(self):
        # Its options live in the fuse process, so `upperdir=` is absent from the
        # line. Treating that as "not an overlay" would force a working host --
        # one using fuse-overlayfs -- to read-only.
        merged = str(self.base / "merged")
        self.mountinfo_path.write_text(
            self.entry(merged, "user_id=1000,group_id=1000", fstype="fuse.fuse-overlayfs"))
        self.assertEqual(0, self.run_check(merged))

    def test_a_fuse_overlayfs_mount_with_a_trailing_separator_is_in_force(self):
        merged = str(self.base / "merged")
        self.mountinfo_path.write_text(
            self.entry(merged, "user_id=1000,group_id=1000", fstype="fuse.fuse-overlayfs"))
        self.assertEqual(0, self.run_check(merged + "/"))

    def test_a_plain_fuse_mount_is_not_in_force(self):
        # fuse-overlayfs is the only fuse type that is an overlay; an sshfs or a
        # bind under fuse is the tree itself.
        merged = str(self.base / "merged")
        self.mountinfo_path.write_text(self.entry(merged, "rw", fstype="fuse.sshfs"))
        self.assertNotEqual(0, self.run_check(merged))

    def test_a_virtiofs_mount_is_not_in_force(self):
        merged = str(self.base / "merged")
        self.mountinfo_path.write_text(self.entry(merged, "rw", fstype="virtiofs"))
        self.assertNotEqual(0, self.run_check(merged))

    def test_a_missing_upper_directory_is_not_in_force(self):
        merged = str(self.base / "merged")
        options = "lowerdir=/l,upperdir=%s,workdir=%s" % (self.base / "upper", self.base / "work")
        self.mountinfo_path.write_text(self.entry(merged, options))
        self.assertNotEqual(0, self.run_check(merged, base_upper_exists=False))


class AgentAndBaseKitTest(unittest.TestCase):
    """`agent-sbx.sh` selects the v3 mixin, base kit, and per-project agent home."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = pathlib.Path(self.tmp.name)
        self.home = base / "home"
        self.project = self.home / "git" / "project"
        self.project.mkdir(parents=True)
        self.config = base / "config"

        self.junie_ro = self.config / "agent-sbx" / "junie_ro" / "_junie"
        self.junie_ro.mkdir(parents=True)
        (self.junie_ro / "AGENTS.md").write_text("junie agents\n")
        (self.junie_ro / "docs").mkdir()
        (self.junie_ro / "tools").mkdir()

        self.gemini_ro = self.config / "agent-sbx" / "gemini_ro" / "_gemini"
        (self.gemini_ro / "antigravity-cli" / "skills").mkdir(parents=True)
        (self.gemini_ro / "antigravity-cli" / "rules").mkdir(parents=True)
        (self.gemini_ro / "config").mkdir(parents=True)
        (self.gemini_ro / "antigravity-cli" / "antigravity-oauth-token").write_text("oauth\n")
        (self.gemini_ro / "antigravity-cli" / "antigravity-oauth-token-unified").write_text(
            "oauth-unified\n"
        )
        (self.gemini_ro / "antigravity-cli" / "settings.json").write_text('{"theme":"dark"}\n')
        (self.gemini_ro / "antigravity-cli" / "settings.json").chmod(0o400)
        (self.gemini_ro / "config" / "mcp_config.json").write_text('{"mcpServers":{}}\n')
        (self.gemini_ro / "config" / "mcp_config.json").chmod(0o400)

        bindir = base / "bin"
        bindir.mkdir()
        stub = bindir / "sbx"
        stub.write_text('#!/bin/sh\nprintf \'%s\\n\' "$@" > "$SBX_ARGV"\n')
        stub.chmod(0o755)

        self.argv = base / "argv"
        self.env = {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.config),
            "PATH": "%s:/usr/bin:/bin" % bindir,
            "SBX_ARGV": str(self.argv),
            "AGENT_SBX_UV": "0",
            "AGENT_SBX_PNPM": "0",
        }

    def run_script(self, args=(), extra_env=None):
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["bash", str(SCRIPT), *args],
            cwd=self.project,
            env=env,
            capture_output=True,
            text=True,
        )

    def passed_args(self):
        return self.argv.read_text().splitlines()

    def test_default_selects_junie_mixin_and_shared_base_kit(self):
        done = self.run_script()
        self.assertEqual(0, done.returncode, done.stderr)
        args = self.passed_args()
        self.assertIn(str(ROOT / "common-mixin"), args)
        self.assertIn(str(ROOT / "junie-mixin"), args)
        self.assertIn("ghcr.io/facboy/agent-sbx:latest", args)
        self.assertIn("SBX_AGENT=junie", args)
        self.assertIn("ollama", args)
        self.assertEqual("junie-project", args[args.index("--name") + 1])

    def test_agy_alias_and_antigravity_select_antigravity_mixin(self):
        for flag in (["--agent", "agy"], ["--agent=antigravity"]):
            with self.subTest(flag=flag):
                if self.argv.exists():
                    self.argv.unlink()
                done = self.run_script(flag)
                self.assertEqual(0, done.returncode, done.stderr)
                args = self.passed_args()
                self.assertIn(str(ROOT / "common-mixin"), args)
                self.assertIn(str(ROOT / "antigravity-mixin"), args)
                self.assertIn("ghcr.io/facboy/agent-sbx:latest", args)
                self.assertIn("SBX_AGENT=antigravity", args)
                self.assertNotIn("ollama", args)
                self.assertEqual("antigravity-project", args[args.index("--name") + 1])
                self.assertTrue(any(a.startswith("GEMINI_HOME=") for a in args))
                self.assertTrue(any(a.startswith("ANTIGRAVITY_GEMINI_DIR=") for a in args))

    def test_env_var_selects_agent_and_base_kit(self):
        done = self.run_script(extra_env={
            "AGENT_SBX_AGENT": "agy",
            "AGENT_SBX_BASE_KIT": "docker/sbx-kit-shell:1.0.4",
            "AGENT_SBX_NAME": "custom-env-name",
        })
        self.assertEqual(0, done.returncode, done.stderr)
        args = self.passed_args()
        self.assertIn(str(ROOT / "common-mixin"), args)
        self.assertIn(str(ROOT / "antigravity-mixin"), args)
        self.assertIn("docker/sbx-kit-shell:1.0.4", args)
        self.assertEqual("custom-env-name", args[args.index("--name") + 1])

    def test_cli_base_kit_flag_overrides_base_kit(self):
        done = self.run_script(["--agent", "junie", "--base-kit", "custom/base:1.0", "--name", "custom-cli-name"])
        self.assertEqual(0, done.returncode, done.stderr)
        args = self.passed_args()
        self.assertIn("custom/base:1.0", args)
        self.assertIn(str(ROOT / "common-mixin"), args)
        self.assertIn(str(ROOT / "junie-mixin"), args)
        self.assertEqual("custom-cli-name", args[args.index("--name") + 1])

    def test_default_name_sanitizes_underscores(self):
        proj = self.project.parent / "my_proj"
        proj.mkdir()
        done = subprocess.run(
            ["bash", str(SCRIPT), "--agent", "agy"],
            cwd=proj,
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(0, done.returncode, done.stderr)
        args = self.passed_args()
        self.assertEqual("antigravity-my-proj", args[args.index("--name") + 1])

    def test_invalid_agent_is_rejected(self):
        done = self.run_script(["--agent", "unknown"])
        self.assertNotEqual(0, done.returncode)
        self.assertIn("junie or antigravity", done.stderr)
        self.assertFalse(self.argv.exists())

    def test_gemini_home_links_and_seeds_writable_state_without_clobbering(self):
        (self.gemini_ro / "AGENTS.md").write_text("gemini agents\n")
        done = self.run_script(["--agent", "agy"])
        self.assertEqual(0, done.returncode, done.stderr)
        gemini_homes = list((self.config / "agent-sbx" / "sbx-state").glob("*/_gemini"))
        self.assertEqual(1, len(gemini_homes))
        gh = gemini_homes[0]
        self.assertEqual((gh / "AGENTS.md").resolve(), (self.gemini_ro / "AGENTS.md").resolve())
        self.assertEqual((gh / "docs").resolve(), (self.junie_ro / "docs").resolve())
        self.assertEqual((gh / "tools").resolve(), (self.junie_ro / "tools").resolve())
        self.assertFalse((gh / "antigravity-cli" / "antigravity-oauth-token").exists())
        self.assertFalse((gh / "antigravity-cli" / "antigravity-oauth-token").is_symlink())
        self.assertFalse((gh / "antigravity-cli" / "antigravity-oauth-token-unified").exists())
        self.assertFalse((gh / "antigravity-cli" / "antigravity-oauth-token-unified").is_symlink())
        self.assertFalse(any("antigravity-oauth-token" in arg for arg in self.passed_args()))
        self.assertEqual(
            (gh / "antigravity-cli" / "skills").resolve(),
            (self.gemini_ro / "antigravity-cli" / "skills").resolve(),
        )
        unified = gh / "antigravity-cli" / "antigravity-oauth-token-unified"
        unified.write_text('{"unified":true}\n')
        settings = gh / "antigravity-cli" / "settings.json"
        self.assertFalse(settings.is_symlink())
        self.assertTrue(os.access(settings, os.W_OK))
        settings.write_text('{"custom":true}\n')
        done2 = self.run_script(["--agent", "agy"])
        self.assertEqual(0, done2.returncode, done2.stderr)
        self.assertEqual('{"custom":true}\n', settings.read_text())
        self.assertEqual('{"unified":true}\n', unified.read_text())
        unified.unlink()
        unified.symlink_to(self.gemini_ro / "antigravity-cli" / "antigravity-oauth-token-unified")
        done3 = self.run_script(["--agent", "agy"])
        self.assertEqual(0, done3.returncode, done3.stderr)
        self.assertFalse(unified.exists())
        self.assertFalse(unified.is_symlink())

    def test_antigravity_runs_with_only_gemini_ro_populated(self):
        for item in self.junie_ro.iterdir():
            if item.is_dir():
                item.rmdir()
            else:
                item.unlink()
        self.junie_ro.rmdir()
        done = self.run_script(["--agent", "agy"])
        self.assertEqual(0, done.returncode, done.stderr)
        args = self.passed_args()
        self.assertNotIn("%s:ro" % self.junie_ro, args)
        self.assertNotIn("%s:ro" % self.gemini_ro, args)
        self.assertIn("%s:ro" % (self.gemini_ro / "antigravity-cli" / "skills"), args)
        self.assertIn("JB_IDE_PROJECT=%s" % self.project, args)

    def test_antigravity_fails_when_both_views_are_missing(self):
        for path in (self.junie_ro, self.gemini_ro):
            for child in sorted(path.rglob("*"), reverse=True):
                if child.is_dir():
                    child.rmdir()
                else:
                    child.unlink()
            path.rmdir()
        done = self.run_script(["--agent", "agy"])
        self.assertNotEqual(0, done.returncode)
        self.assertIn("setup-agent-sbx.sh", done.stderr)
        self.assertFalse(self.argv.exists())

    def test_legacy_junie_sbx_toml_falls_back_with_deprecation_warning(self):
        (self.project / ".junie").mkdir()
        (self.project / ".junie" / "sbx.toml").write_text("uv = false\n")
        done = self.run_script()
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertIn(".junie/sbx.toml is deprecated; move it to .sbx/config.toml", done.stderr)
        self.assertIn("AGENT_SBX_UV=0", self.passed_args())

    def test_project_name_with_spaces_and_commas_is_sanitized_in_state_dir(self):
        special = self.home / "git" / "my project,v2"
        special.mkdir(parents=True)
        done = subprocess.run(
            ["bash", str(SCRIPT)], cwd=special, env=self.env, capture_output=True, text=True
        )
        self.assertEqual(0, done.returncode, done.stderr)
        args = self.passed_args()
        self.assertIn("JB_IDE_PROJECT=%s" % special, args)
        state_dirs = [p.name for p in (self.config / "agent-sbx" / "sbx-state").iterdir()]
        self.assertEqual(1, len(state_dirs))
        self.assertTrue(state_dirs[0].startswith("my_project_v2-"), state_dirs[0])

    def test_init_junie_home_replaces_symlinked_sessions_and_index(self):
        done = self.run_script()
        self.assertEqual(0, done.returncode, done.stderr)
        state_dir = next((self.config / "agent-sbx" / "sbx-state").iterdir())
        junie_home = state_dir / "_junie"
        host_target = self.home / "host-target"
        host_target.mkdir()
        canary = host_target / "canary"
        canary.write_text("original")
        sessions_dir = junie_home / "sessions"
        for child in sessions_dir.iterdir():
            child.unlink()
        sessions_dir.rmdir()
        sessions_dir.symlink_to(host_target)
        (self.junie_ro / "sessions").mkdir(exist_ok=True)
        (self.junie_ro / "sessions" / "index.jsonl").write_text(
            '{"sessionId": "session-1", "projectDir": "%s"}\n' % self.project
        )
        (self.junie_ro / "sessions" / "session-1").mkdir()

        done = self.run_script()
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertFalse(sessions_dir.is_symlink())
        self.assertTrue(sessions_dir.is_dir())
        self.assertFalse((host_target / "index.jsonl").exists())
        self.assertFalse((host_target / "session-1").exists())

    def test_init_gemini_home_replaces_symlinked_antigravity_cli_and_settings(self):
        done = self.run_script(["--agent", "agy"])
        self.assertEqual(0, done.returncode, done.stderr)
        state_dir = next((self.config / "agent-sbx" / "sbx-state").iterdir())
        gemini_home = state_dir / "_gemini"
        host_target = self.home / "host-gemini-target"
        host_target.mkdir()
        (host_target / "antigravity-oauth-token").write_text("keep")
        cli_dir = gemini_home / "antigravity-cli"
        for child in cli_dir.iterdir():
            child.unlink()
        cli_dir.rmdir()
        cli_dir.symlink_to(host_target)
        settings_src = self.gemini_ro / "antigravity-cli" / "settings.json"
        if not settings_src.exists():
            settings_src.write_text('{"a": 1}\n')

        done = self.run_script(["--agent", "agy"])
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertFalse(cli_dir.is_symlink())
        self.assertTrue(cli_dir.is_dir())
        self.assertTrue((host_target / "antigravity-oauth-token").exists())
        self.assertFalse((host_target / "settings.json").exists())

    def test_host_junie_instances_is_never_mounted(self):
        instances = self.home / ".junie" / "instances"
        instances.mkdir(parents=True)
        (instances / "other.json").write_text('{"project_path": "/other", "port": 12345}\n')
        for agent_args in ([], ["--agent", "agy"]):
            self.argv.unlink(missing_ok=True)
            done = self.run_script(agent_args)
            self.assertEqual(0, done.returncode, done.stderr)
            args = self.passed_args()
            self.assertNotIn("%s:ro" % instances, args)
            self.assertNotIn("JB_IDE_HOST_DIR=%s" % instances, args)

    def test_workspace_idea_and_git_protection_mounts_are_passed(self):
        (self.project / ".idea").mkdir()
        (self.project / ".git" / "hooks").mkdir(parents=True)
        (self.project / ".git" / "config").write_text("[core]\n")
        done = self.run_script()
        self.assertEqual(0, done.returncode, done.stderr)
        args = self.passed_args()
        self.assertIn("%s:ro" % (self.project / ".idea"), args)
        self.assertIn(str(self.project / ".git"), args)
        self.assertIn("%s:ro" % (self.project / ".git" / "hooks"), args)
        self.assertIn("%s:ro" % (self.project / ".git" / "config"), args)

    def test_symlinked_idea_and_git_are_not_mounted_as_protections(self):
        outside = self.home / "outside-target"
        outside.mkdir()
        (self.project / ".idea").symlink_to(outside)
        (self.project / ".git").symlink_to(outside)
        done = self.run_script()
        self.assertEqual(0, done.returncode, done.stderr)
        args = self.passed_args()
        self.assertNotIn("%s:ro" % (self.project / ".idea"), args)
        self.assertNotIn(str(self.project / ".git"), args)

    def test_git_worktree_mounts_dot_git_file_and_commondir_protections(self):
        main_git = self.home / "git" / "main-repo" / ".git"
        (main_git / "hooks").mkdir(parents=True)
        (main_git / "objects").mkdir(parents=True)
        (main_git / "HEAD").write_text("ref: refs/heads/main\n")
        (main_git / "config").write_text("[core]\n")
        wt_gitdir = main_git / "worktrees" / "wt1"
        wt_gitdir.mkdir(parents=True)
        (wt_gitdir / "HEAD").write_text("ref: refs/heads/main\n")
        (wt_gitdir / "commondir").write_text("../..\n")
        (wt_gitdir / "gitdir").write_text("%s\n" % (self.project / ".git"))
        (wt_gitdir / "config.worktree").write_text("[core]\n")
        (self.project / ".git").write_text("gitdir: %s\n" % wt_gitdir)

        done = self.run_script()
        self.assertEqual(0, done.returncode, done.stderr)
        args = self.passed_args()
        self.assertIn("%s:ro" % (self.project / ".git"), args)
        self.assertIn(str(wt_gitdir.resolve()), args)
        self.assertIn("%s:ro" % (wt_gitdir.resolve() / "commondir"), args)
        self.assertIn("%s:ro" % (wt_gitdir.resolve() / "gitdir"), args)
        self.assertIn("%s:ro" % (wt_gitdir.resolve() / "config.worktree"), args)
        self.assertIn(str(main_git.resolve()), args)
        self.assertIn("%s:ro" % (main_git.resolve() / "hooks"), args)
        self.assertIn("%s:ro" % (main_git.resolve() / "config"), args)

    def test_git_worktree_pointing_outside_valid_gitdir_still_locks_dot_git_file(self):
        bogus = self.home / "not-a-gitdir"
        bogus.mkdir()
        (self.project / ".git").write_text("gitdir: %s\n" % bogus)

        done = self.run_script()
        self.assertEqual(0, done.returncode, done.stderr)
        args = self.passed_args()
        self.assertIn("%s:ro" % (self.project / ".git"), args)
        self.assertNotIn(str(bogus), args)

    def test_git_worktree_commondir_pointing_to_arbitrary_host_dir_is_not_mounted(self):
        host_ssh = self.home / "ssh-mock"
        host_ssh.mkdir()
        main_git = self.home / "git" / "main-repo" / ".git"
        wt_gitdir = main_git / "worktrees" / "wt1"
        wt_gitdir.mkdir(parents=True)
        (wt_gitdir / "HEAD").write_text("ref: refs/heads/main\n")
        (wt_gitdir / "gitdir").write_text("%s\n" % (self.project / ".git"))
        (wt_gitdir / "commondir").write_text("%s\n" % host_ssh)
        (self.project / ".git").write_text("gitdir: %s\n" % wt_gitdir)

        done = self.run_script()
        self.assertEqual(0, done.returncode, done.stderr)
        args = self.passed_args()
        self.assertIn("%s:ro" % (self.project / ".git"), args)
        self.assertNotIn(str(host_ssh), args)
        self.assertNotIn(str(wt_gitdir.resolve()), args)

    def test_forged_in_project_git_file_cannot_mount_foreign_gitdir_or_commondir(self):
        host_ssh = self.home / "ssh-mock"
        host_ssh.mkdir()
        fake_git = self.project / ".fakegit"
        fake_git.mkdir()
        (fake_git / "HEAD").write_text("ref: refs/heads/main\n")
        (fake_git / "commondir").write_text("%s\n" % host_ssh)
        (self.project / ".git").write_text("gitdir: .fakegit\n")

        done = self.run_script()
        self.assertEqual(0, done.returncode, done.stderr)
        args = self.passed_args()
        self.assertNotIn(str(host_ssh), args)

        # Even pointing at a real repo without a matching `gitdir` backref is rejected.
        real_git = self.home / "git" / "other-repo" / ".git"
        (real_git / "objects").mkdir(parents=True)
        (real_git / "HEAD").write_text("ref: refs/heads/main\n")
        (self.project / ".git").write_text("gitdir: %s\n" % real_git)

        self.argv.unlink()
        done2 = self.run_script()
        self.assertEqual(0, done2.returncode, done2.stderr)
        self.assertNotIn(str(real_git.resolve()), self.passed_args())

    def test_custom_mounts_cannot_shadow_protected_workspace_paths(self):
        (self.project / ".sbx").mkdir()
        (self.project / ".git" / "hooks").mkdir(parents=True)
        (self.project / ".git" / "config").write_text("[core]\n")
        (self.project / ".idea").mkdir()
        for entry in (".git", ".git/hooks", ".git/config", ".idea", "."):
            (self.project / ".sbx" / "config.toml").write_text('mounts = ["%s"]\n' % entry)
            done = self.run_script()
            self.assertNotEqual(0, done.returncode, entry)
            self.assertIn("protected workspace path", done.stderr)
            self.assertFalse(self.argv.exists())

    def test_ro_mount_approval_cannot_be_escalated_to_rw(self):
        (self.home / "datasets").mkdir()
        (self.project / ".sbx").mkdir()
        (self.project / ".sbx" / "config.toml").write_text('mounts = ["~/datasets:ro"]\n')
        done = self.run_script(extra_env={"AGENT_SBX_APPROVE_MOUNTS": str(self.home / "datasets")})
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertIn("%s:ro" % (self.home / "datasets"), self.passed_args())

        # Re-running with :ro succeeds without re-approval.
        self.argv.unlink()
        done_ro = self.run_script()
        self.assertEqual(0, done_ro.returncode, done_ro.stderr)
        self.assertIn("%s:ro" % (self.home / "datasets"), self.passed_args())

        # Dropping :ro in .sbx/config.toml is refused until RW is explicitly approved.
        self.argv.unlink()
        (self.project / ".sbx" / "config.toml").write_text('mounts = ["~/datasets"]\n')
        done_rw = self.run_script()
        self.assertNotEqual(0, done_rw.returncode)
        self.assertIn("not approved (read-write)", done_rw.stderr)
        self.assertFalse(self.argv.exists())

        # Approving RW succeeds and also satisfies :ro afterwards.
        done_rw_ok = self.run_script(
            extra_env={"AGENT_SBX_APPROVE_MOUNTS": str(self.home / "datasets")}
        )
        self.assertEqual(0, done_rw_ok.returncode, done_rw_ok.stderr)
        self.assertIn(str(self.home / "datasets"), self.passed_args())

        self.argv.unlink()
        (self.project / ".sbx" / "config.toml").write_text('mounts = ["~/datasets:ro"]\n')
        done_ro_after_rw = self.run_script()
        self.assertEqual(0, done_ro_after_rw.returncode, done_ro_after_rw.stderr)
        self.assertIn("%s:ro" % (self.home / "datasets"), self.passed_args())

    def test_config_home_files_and_sbx_state_are_refused_even_when_approved(self):
        (self.project / ".sbx").mkdir()
        cfg_root = self.config / "agent-sbx"
        cfg_root.mkdir(parents=True, exist_ok=True)
        win_secret = cfg_root / "win-bridge.secret"
        win_secret.write_text("a" * 64)
        relayd_toml = cfg_root / "relayd.toml"
        relayd_toml.write_text("allow_tools = []\n")
        sbx_state = cfg_root / "sbx-state"
        sbx_state.mkdir(exist_ok=True)

        for target in (win_secret, relayd_toml, sbx_state):
            (self.project / ".sbx" / "config.toml").write_text('mounts = ["%s"]\n' % target)
            done = self.run_script(extra_env={"AGENT_SBX_APPROVE_MOUNTS": str(target)})
            self.assertNotEqual(0, done.returncode, target)
            self.assertIn("sandbox configuration directory", done.stderr)
            self.assertFalse(self.argv.exists())

    def test_absent_git_hooks_directory_is_created_and_mounted_ro(self):
        (self.project / ".git").mkdir()
        hooks = self.project / ".git" / "hooks"
        self.assertFalse(hooks.exists())

        done = self.run_script()
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertTrue(hooks.is_dir())
        self.assertIn("%s:ro" % hooks, self.passed_args())

    def test_local_bin_mounts_only_needed_binaries_not_whole_directory(self):
        local_bin = self.home / ".local" / "bin"
        local_bin.mkdir(parents=True)
        (local_bin / "junie").write_text("#!/bin/sh\n")
        (local_bin / "agy").write_text("#!/bin/sh\n")
        (local_bin / "uv").write_text("#!/bin/sh\n")
        (local_bin / "uvx").write_text("#!/bin/sh\n")
        (local_bin / "personal-secret").write_text("secret\n")

        done_junie = self.run_script(extra_env={"AGENT_SBX_UV": "1"})
        self.assertEqual(0, done_junie.returncode, done_junie.stderr)
        args = self.passed_args()
        self.assertNotIn("%s:ro" % local_bin, args)
        self.assertIn("%s:ro" % (local_bin / "junie"), args)
        self.assertIn("%s:ro" % (local_bin / "uv"), args)
        self.assertIn("%s:ro" % (local_bin / "uvx"), args)
        self.assertNotIn("%s:ro" % (local_bin / "agy"), args)
        self.assertNotIn("%s:ro" % (local_bin / "personal-secret"), args)

        self.argv.unlink()
        done_agy = self.run_script(["--agent", "agy"], extra_env={"AGENT_SBX_UV": "0"})
        self.assertEqual(0, done_agy.returncode, done_agy.stderr)
        args_agy = self.passed_args()
        self.assertNotIn("%s:ro" % local_bin, args_agy)
        self.assertIn("%s:ro" % (local_bin / "agy"), args_agy)
        self.assertNotIn("%s:ro" % (local_bin / "uv"), args_agy)
        self.assertNotIn("%s:ro" % (local_bin / "junie"), args_agy)

    def test_init_gemini_home_replaces_symlinked_settings_json_without_touching_target(self):
        settings_src = self.gemini_ro / "antigravity-cli" / "settings.json"
        expected = settings_src.read_text()
        done = self.run_script(["--agent", "agy"])
        self.assertEqual(0, done.returncode, done.stderr)
        state_dir = next((self.config / "agent-sbx" / "sbx-state").iterdir())
        settings_dst = state_dir / "_gemini" / "antigravity-cli" / "settings.json"
        host_target = self.home / "host-settings-target.json"
        host_target.write_text('{"host": "untouched"}\n')
        settings_dst.unlink()
        settings_dst.symlink_to(host_target)

        done2 = self.run_script(["--agent", "agy"])
        self.assertEqual(0, done2.returncode, done2.stderr)
        self.assertFalse(settings_dst.is_symlink())
        self.assertEqual(expected, settings_dst.read_text())
        self.assertEqual(0o600, settings_dst.stat().st_mode & 0o777)
        self.assertEqual('{"host": "untouched"}\n', host_target.read_text())
