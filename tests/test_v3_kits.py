"""Tests for Sandbox Kit v3 mixins, shared scripts, and Antigravity relay sync."""
import fcntl
import json
import os
import pathlib
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
COMMON_BIN = ROOT / "common-mixin" / "files" / "home" / ".local" / "bin"


def free_loopback_port():
    """Reserve and release an unused TCP port on IPv4 loopback."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


class SharedMixinScriptsTest(unittest.TestCase):
    """Shared helper scripts live once in `common-mixin/` and Junie-only scripts in `junie-mixin/`."""

    def test_common_mixin_holds_shared_scripts(self):
        self.assertEqual(
            {"agent-init.sh", "jb-ide-relay.sh", "jb-ide-relay-endpoint.py"},
            {p.name for p in COMMON_BIN.iterdir()},
        )

    def test_junie_mixin_holds_only_tty_filter_scripts(self):
        mixin_bin = ROOT / "junie-mixin" / "files" / "home" / ".local" / "bin"
        self.assertEqual(
            {"junie-tty-filter.sh", "junie-tty-filter.py"},
            {p.name for p in mixin_bin.iterdir()},
        )

    def test_antigravity_mixin_and_kit_have_no_script_copies(self):
        self.assertFalse((ROOT / "antigravity-mixin" / "files").exists())
        self.assertFalse((ROOT / "kit" / "files").exists())


class StubRelayDaemon:
    """Minimal TCP server answering `health` and `mcp-port` preambles."""

    def __init__(self, mcp_port):
        self.mcp_port = mcp_port
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self._stop = False
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._stop:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                break
            try:
                line = conn.makefile("r", encoding="utf-8", errors="replace").readline().strip()
                parts = line.split()
                if parts == ["JUNIE-RELAY", "1", "health"]:
                    conn.sendall(b"JUNIE-RELAY 1 ok 4\n")
                elif len(parts) >= 3 and parts[:3] == ["JUNIE-RELAY", "1", "mcp-port"]:
                    conn.sendall(("JUNIE-RELAY 1 mcp-port %s\n" % self.mcp_port).encode())
            except OSError:
                pass
            finally:
                conn.close()

    def close(self):
        self._stop = True
        try:
            self.sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2)


class AntigravityMcpRelaySyncTest(unittest.TestCase):
    """`jb-ide-relay.sh` mirrors the host IDE MCP port into `mcp_config.json`."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = pathlib.Path(self.tmp.name)
        self.project = base / "project"
        self.project.mkdir()
        self.host_dir = base / "host-instances"
        self.host_dir.mkdir()
        (self.host_dir / "1234.json").write_text(
            json.dumps({"project_path": str(self.project), "port": 12345, "rpc_token": "tok"})
        )
        self.instances_dir = base / "sandbox-instances"
        self.junie_home = base / "junie-home"
        self.gemini_home = base / "gemini-home"
        self.mcp_config = self.gemini_home / "config" / "mcp_config.json"
        self.mcp_config.parent.mkdir(parents=True)
        self.mcp_config.write_text(
            json.dumps({"mcpServers": {"mcp-gateway": {"serverUrl": "http://127.0.0.1:9000"}}})
        )
        self.pair_dir = base / "pair"
        self.pair_dir.mkdir()

        self.addCleanup(self._kill_recorded_endpoints)
        self.daemon = StubRelayDaemon(str(free_loopback_port()))
        self.addCleanup(self.daemon.close)

    def _kill_recorded_endpoints(self):
        records_dir = self.junie_home / "jb-ide-relay"
        if not records_dir.is_dir():
            return
        for rec in records_dir.iterdir():
            if not rec.is_file():
                continue
            parts = rec.read_text().split()
            if len(parts) >= 2 and parts[1].isdigit():
                try:
                    os.kill(int(parts[1]), signal.SIGTERM)
                except OSError:
                    pass

    def run_relay(self):
        env = dict(os.environ)
        env.update({
            "JUNIE_HOME": str(self.junie_home),
            "GEMINI_HOME": str(self.gemini_home),
            "JB_IDE_INSTANCES_DIR": str(self.instances_dir),
            "JB_IDE_HOST_DIR": str(self.host_dir),
            "JB_IDE_HOST": "127.0.0.1",
            "JB_IDE_RELAY_PORT": str(self.daemon.port),
            "JB_IDE_ENDPOINT": str(COMMON_BIN / "jb-ide-relay-endpoint.py"),
            "JB_IDE_PROJECT": str(self.project),
            "JB_IDE_PAIR_DIR": str(self.pair_dir),
            "JB_IDE_MCP_CONFIG": str(self.mcp_config),
            "JB_IDE_RELAY_SECRET": "testsecret",
        })
        return subprocess.run(
            ["sh", str(COMMON_BIN / "jb-ide-relay.sh")],
            cwd=self.project,
            env=env,
            capture_output=True,
            text=True,
        )

    def read_servers(self):
        return json.loads(self.mcp_config.read_text())["mcpServers"]

    def test_registers_updates_and_clears_jetbrains_ide_preserving_gateway(self):
        port1 = int(self.daemon.mcp_port)
        done = self.run_relay()
        self.assertEqual(0, done.returncode, done.stderr)
        servers = self.read_servers()
        self.assertEqual(servers["mcp-gateway"], {"serverUrl": "http://127.0.0.1:9000"})
        self.assertEqual(
            servers["jetbrains-ide"], {"serverUrl": "http://localhost:%d/stream" % port1}
        )

        port2 = free_loopback_port()
        self.daemon.mcp_port = str(port2)
        done2 = self.run_relay()
        self.assertEqual(0, done2.returncode, done2.stderr)
        servers2 = self.read_servers()
        self.assertEqual(servers2["mcp-gateway"], {"serverUrl": "http://127.0.0.1:9000"})
        self.assertEqual(
            servers2["jetbrains-ide"], {"serverUrl": "http://localhost:%d/stream" % port2}
        )

        self.daemon.mcp_port = "none"
        done3 = self.run_relay()
        self.assertEqual(0, done3.returncode, done3.stderr)
        servers3 = self.read_servers()
        self.assertEqual(servers3["mcp-gateway"], {"serverUrl": "http://127.0.0.1:9000"})
        self.assertNotIn("jetbrains-ide", servers3)

    def test_clears_stale_jetbrains_ide_when_daemon_is_down(self):
        port1 = int(self.daemon.mcp_port)
        self.assertEqual(0, self.run_relay().returncode)
        self.assertEqual(
            self.read_servers()["jetbrains-ide"],
            {"serverUrl": "http://localhost:%d/stream" % port1},
        )

        self.daemon.close()
        done = self.run_relay()
        self.assertEqual(0, done.returncode, done.stderr)
        servers = self.read_servers()
        self.assertEqual(servers["mcp-gateway"], {"serverUrl": "http://127.0.0.1:9000"})
        self.assertNotIn("jetbrains-ide", servers)


class StubV5RelayDaemon:
    """Minimal protocol v5 TCP server answering `health`, `instances`, and `mcp-port`."""

    def __init__(self, project_path, mcp_port):
        self.project_path = project_path
        self.mcp_port = mcp_port
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self._stop = False
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._stop:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                break
            try:
                line = conn.makefile("r", encoding="utf-8", errors="replace").readline().strip()
                parts = line.split()
                if parts == ["JUNIE-RELAY", "1", "health"]:
                    conn.sendall(b"JUNIE-RELAY 1 ok 5\n")
                elif len(parts) == 4 and parts[:3] == ["JUNIE-RELAY", "1", "instances"]:
                    entries = [{
                        "project_path": self.project_path,
                        "port": 65003,
                        "has_pair_socket": True,
                    }]
                    conn.sendall(
                        b"JUNIE-RELAY 1 instances "
                        + json.dumps(entries).encode("utf-8")
                        + b"\n"
                    )
                elif len(parts) >= 3 and parts[:3] == ["JUNIE-RELAY", "1", "mcp-port"]:
                    conn.sendall(("JUNIE-RELAY 1 mcp-port %s\n" % self.mcp_port).encode())
            except OSError:
                pass
            finally:
                conn.close()

    def close(self):
        self._stop = True
        try:
            self.sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2)


class ProtocolV5RelaySyncTest(unittest.TestCase):
    """`jb-ide-relay.sh` discovers instances from a v5 daemon without a local `host_dir`."""

    def test_publishes_instance_without_host_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            project = base / "project"
            project.mkdir()
            instances_dir = base / "sandbox-instances"
            junie_home = base / "junie-home"
            pair_dir = base / "pair"
            pair_dir.mkdir()
            mcp_port = free_loopback_port()
            daemon = StubV5RelayDaemon(str(project), str(mcp_port))
            self.addCleanup(daemon.close)

            def cleanup_records():
                records = junie_home / "jb-ide-relay"
                if not records.is_dir():
                    return
                for record in records.iterdir():
                    parts = record.read_text().strip().split()
                    if len(parts) == 2 and parts[1].isdigit():
                        try:
                            os.kill(int(parts[1]), signal.SIGTERM)
                        except OSError:
                            pass

            self.addCleanup(cleanup_records)

            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(base),
                "JUNIE_HOME": str(junie_home),
                "JB_IDE_INSTANCES_DIR": str(instances_dir),
                "JB_IDE_HOST_DIR": str(base / "nonexistent-host-dir"),
                "JB_IDE_HOST": "127.0.0.1",
                "JB_IDE_RELAY_PORT": str(daemon.port),
                "JB_IDE_RELAY_PORT_SPAN": "0",
                "JB_IDE_PROJECT": str(project),
                "JB_IDE_RELAY_SECRET": "a" * 64,
                "JB_IDE_PAIR_DIR": str(pair_dir),
                "JB_IDE_ENDPOINT": str(COMMON_BIN / "jb-ide-relay-endpoint.py"),
            }
            done = subprocess.run(
                ["sh", str(COMMON_BIN / "jb-ide-relay.sh")],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(0, done.returncode, done.stderr)
            published = list(instances_dir.glob("*.json"))
            self.assertEqual(1, len(published))
            info = json.loads(published[0].read_text())
            self.assertEqual(str(project), info["project_path"])
            self.assertIn("pair_socket", info)
            self.assertNotIn("has_pair_socket", info)


class SetupGeminiBindfsTest(unittest.TestCase):
    """`setup-agent-sbx.sh` exposes `~/.gemini` read-only when present."""

    def test_mounts_gemini_ro_when_dot_gemini_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            home = base / "home"
            (home / ".gemini").mkdir(parents=True)
            config = base / "config"
            junie_view = config / "agent-sbx" / "junie_ro" / "_junie"
            junie_view.mkdir(parents=True)

            bindir = base / "bin"
            bindir.mkdir()
            log = base / "bindfs.log"
            mount_stub = bindir / "mount"
            mount_stub.write_text("#!/bin/sh\nprintf '%s\\n' " + str(junie_view) + "\n")
            mount_stub.chmod(0o755)
            bindfs_stub = bindir / "bindfs"
            bindfs_stub.write_text('#!/bin/sh\nprintf \'%s\\n\' "$*" >> "$BINDFS_LOG"\n')
            bindfs_stub.chmod(0o755)

            env = {
                "HOME": str(home),
                "XDG_CONFIG_HOME": str(config),
                "PATH": "%s:/usr/bin:/bin" % bindir,
                "BINDFS_LOG": str(log),
                "AGENT_SBX_KEEP_SSH_AGENT": "1",
                "AGENT_SBX_ALLOW_CLIPBOARD": "1",
            }
            done = subprocess.run(
                ["bash", str(ROOT / "setup-agent-sbx.sh")],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(0, done.returncode, done.stderr)
            calls = log.read_text()
            self.assertIn("-r --no-allow-other --resolve-symlinks", calls)
            self.assertIn(str(home / ".gemini"), calls)
            self.assertIn(str(config / "agent-sbx" / "gemini_ro" / "_gemini"), calls)


class AntigravityUnifiedOAuthTest(unittest.TestCase):
    """`antigravity-mixin` and `agent-init.sh` use `antigravity-oauth-token-unified`."""

    def test_mixin_declares_unified_credential_file_and_hosts(self):
        mixin = (ROOT / "antigravity-mixin" / "antigravity-mixin.yaml").read_text()
        self.assertIn(
            'path: "~/.gemini/antigravity-cli/antigravity-oauth-token-unified"',
            mixin,
        )
        self.assertIn("unified: true", mixin)
        self.assertIn("- businessaicode.googleapis.com", mixin)
        self.assertIn("- play.googleapis.com", mixin)

    def test_agent_init_copies_unified_oauth_token_before_symlinking_gemini(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            home = base / "home"
            cli_dir = home / ".gemini" / "antigravity-cli"
            cli_dir.mkdir(parents=True)
            token_path = cli_dir / "antigravity-oauth-token-unified"
            token_path.write_text('{"unified":true}\n')
            gemini_home = base / "gemini-home"
            gemini_home.mkdir()

            env = {
                "PATH": "/usr/bin:/bin",
                "HOME": str(home),
                "GEMINI_HOME": str(gemini_home),
                "AGENT_SBX_UV": "0",
                "AGENT_SBX_PNPM": "0",
            }
            done = subprocess.run(
                ["sh", str(COMMON_BIN / "agent-init.sh")],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(0, done.returncode, done.stderr)
            self.assertTrue((home / ".gemini").is_symlink())
            self.assertEqual((home / ".gemini").resolve(), gemini_home.resolve())
            copied = gemini_home / "antigravity-cli" / "antigravity-oauth-token-unified"
            self.assertTrue(copied.is_file())
            self.assertEqual('{"unified":true}\n', copied.read_text())
            session_marker = (
                gemini_home / "antigravity-cli" / "antigravity-oauth-token-unified-session"
            )
            self.assertTrue(session_marker.is_file())
            self.assertEqual("", session_marker.read_text())

    def test_agent_init_skips_session_marker_without_unified_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            home = base / "home"
            home.mkdir(parents=True)
            gemini_home = base / "gemini-home"
            (gemini_home / "antigravity-cli").mkdir(parents=True)

            env = {
                "PATH": "/usr/bin:/bin",
                "HOME": str(home),
                "GEMINI_HOME": str(gemini_home),
                "AGENT_SBX_UV": "0",
                "AGENT_SBX_PNPM": "0",
            }
            done = subprocess.run(
                ["sh", str(COMMON_BIN / "agent-init.sh")],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(0, done.returncode, done.stderr)
            session_marker = (
                gemini_home / "antigravity-cli" / "antigravity-oauth-token-unified-session"
            )
            self.assertFalse(session_marker.exists())


class KitRootlessDockerTest(unittest.TestCase):
    """`kit/` runs rootless Docker without `sudo`, `docker` group, or `privileged@1`."""

    def test_kit_yaml_omits_dockerd_and_privileged(self):
        kit_yaml = (ROOT / "kit" / "kit.yaml").read_text()
        self.assertNotIn("com.docker.sandbox/dockerd@1", kit_yaml)
        self.assertNotIn("com.docker.sandbox/privileged@1", kit_yaml)
        self.assertIn("com.docker.sandbox/lifecycle@1", kit_yaml)
        self.assertIn("mknod -m 0666 /dev/net/tun c 10 200", kit_yaml)
        self.assertIn("/usr/local/bin/start-rootless-docker", kit_yaml)

    def test_kit_dockerfile_strips_vm_root_and_sets_rootless_docker(self):
        dockerfile = (ROOT / "kit" / "kit.dockerfile").read_text()
        self.assertIn("docker-ce-rootless-extras", dockerfile)
        self.assertIn("fuse-overlayfs", dockerfile)
        self.assertIn("iproute2", dockerfile)
        self.assertIn("slirp4netns", dockerfile)
        self.assertIn("uidmap", dockerfile)
        self.assertIn("rm -f /etc/sudoers.d/agent", dockerfile)
        self.assertIn("gpasswd -d agent sudo", dockerfile)
        self.assertIn("gpasswd -d agent docker", dockerfile)
        self.assertIn("DOCKER_HOST=", dockerfile)
        self.assertIn("/usr/local/bin/start-rootless-docker", dockerfile)
        self.assertIn('runtime_dir="${SBX_DOCKER_RUNTIME_DIR:-/tmp/agent-runtime}"', dockerfile)
        self.assertIn('HOME="${HOME:-/home/agent}"', dockerfile)
        self.assertIn('LABEL com.docker.sandboxes.start-docker="false"', dockerfile)

    def test_start_rootless_docker_writes_daemon_json(self):
        dockerfile = (ROOT / "kit" / "kit.dockerfile").read_text()
        match = re.search(
            r"RUN cat <<'EOF' > /usr/local/bin/start-rootless-docker[^\n]*\n(.*?)\nEOF\n",
            dockerfile,
            re.DOTALL,
        )
        self.assertIsNotNone(match, "start-rootless-docker heredoc not found")
        script_body = match.group(1) + "\n"

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = pathlib.Path(tmpdir)
            script = tmp / "start-rootless-docker"
            script.write_text(script_body)
            script.chmod(0o755)

            sh_check = subprocess.run(["sh", "-n", str(script)], capture_output=True, text=True)
            self.assertEqual(0, sh_check.returncode, sh_check.stderr)

            if shutil.which("shellcheck"):
                sc = subprocess.run(
                    ["shellcheck", "-s", "sh", str(script)], capture_output=True, text=True
                )
                self.assertEqual(0, sc.returncode, sc.stdout + sc.stderr)

            bindir = tmp / "bin"
            bindir.mkdir()
            for tool in ("mkdir", "chmod"):
                tool_bin = shutil.which(tool)
                self.assertIsNotNone(tool_bin)
                (bindir / tool).symlink_to(tool_bin)

            home_dir = tmp / "home"
            home_dir.mkdir()
            config_home = tmp / "config"
            base_env = {
                "HOME": str(home_dir),
                "XDG_CONFIG_HOME": str(config_home),
                "SBX_DOCKER_RUNTIME_DIR": str(tmp / "runtime"),
                "PATH": str(bindir),
            }

            # Without fuse-overlayfs on PATH, falls back to vfs.
            res = subprocess.run([str(script)], env=base_env, capture_output=True, text=True)
            self.assertEqual(0, res.returncode, res.stderr)
            daemon_json = config_home / "docker" / "daemon.json"
            self.assertTrue(daemon_json.is_file())
            self.assertEqual(
                {"features": {"containerd-snapshotter": False}, "storage-driver": "vfs"},
                json.loads(daemon_json.read_text()),
            )

            dockerd_bin = shutil.which("dockerd")
            if dockerd_bin:
                val = subprocess.run(
                    [dockerd_bin, "--validate", "--config-file", str(daemon_json)],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(0, val.returncode, val.stdout + val.stderr)

            # Existing daemon.json is preserved untouched.
            custom_cfg = '{"storage-driver": "overlay2"}\n'
            daemon_json.write_text(custom_cfg)
            res = subprocess.run([str(script)], env=base_env, capture_output=True, text=True)
            self.assertEqual(0, res.returncode, res.stderr)
            self.assertEqual(custom_cfg, daemon_json.read_text())

            # With fuse-overlayfs on PATH and rw /dev/fuse, selects fuse-overlayfs.
            if os.access("/dev/fuse", os.R_OK | os.W_OK):
                daemon_json.unlink()
                stub_fuse = bindir / "fuse-overlayfs"
                stub_fuse.write_text("#!/bin/sh\nexit 0\n")
                stub_fuse.chmod(0o755)
                res = subprocess.run([str(script)], env=base_env, capture_output=True, text=True)
                self.assertEqual(0, res.returncode, res.stderr)
                self.assertEqual(
                    {
                        "features": {"containerd-snapshotter": False},
                        "storage-driver": "fuse-overlayfs",
                    },
                    json.loads(daemon_json.read_text()),
                )
                if dockerd_bin:
                    val = subprocess.run(
                        [dockerd_bin, "--validate", "--config-file", str(daemon_json)],
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(0, val.returncode, val.stdout + val.stderr)

    def test_start_rootless_docker_recovers_stale_socket_and_serializes(self):
        dockerfile = (ROOT / "kit" / "kit.dockerfile").read_text()
        match = re.search(
            r"RUN cat <<'EOF' > /usr/local/bin/start-rootless-docker[^\n]*\n(.*?)\nEOF\n",
            dockerfile,
            re.DOTALL,
        )
        self.assertIsNotNone(match, "start-rootless-docker heredoc not found")
        script_body = match.group(1) + "\n"

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = pathlib.Path(tmpdir)
            script = tmp / "start-rootless-docker"
            script.write_text(script_body)
            script.chmod(0o755)

            bindir = tmp / "bin"
            bindir.mkdir()
            for tool in ("mkdir", "chmod", "rm", "setsid"):
                tool_bin = shutil.which(tool)
                self.assertIsNotNone(tool_bin)
                (bindir / tool).symlink_to(tool_bin)
            flock_bin = shutil.which("flock")
            if flock_bin:
                (bindir / "flock").symlink_to(flock_bin)

            home_dir = tmp / "home"
            home_dir.mkdir()
            config_home = tmp / "config"
            runtime_dir = tmp / "runtime"
            runtime_dir.mkdir()
            marker = tmp / "dockerd-started"

            docker_stub = bindir / "docker"
            docker_stub.write_text("#!/bin/sh\nexit 1\n")
            docker_stub.chmod(0o755)

            rootless_stub = bindir / "dockerd-rootless.sh"
            rootless_stub.write_text(f"#!/bin/sh\n: > '{marker}'\n")
            rootless_stub.chmod(0o755)

            env = {
                "HOME": str(home_dir),
                "XDG_CONFIG_HOME": str(config_home),
                "SBX_DOCKER_RUNTIME_DIR": str(runtime_dir),
                "PATH": str(bindir),
            }

            # 1. Stale socket recovery: unbound AF_UNIX socket + stale pid/state.
            sock_path = runtime_dir / "docker.sock"
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.bind(str(sock_path))
            sock.close()
            self.assertTrue(sock_path.is_socket())
            pid_path = runtime_dir / "docker.pid"
            pid_path.write_text("99999\n")
            rootless_state = runtime_dir / "dockerd-rootless"
            rootless_state.mkdir()
            (rootless_state / "lock").write_text("")

            res = subprocess.run([str(script)], env=env, capture_output=True, text=True)
            self.assertEqual(0, res.returncode, res.stderr)

            deadline = time.monotonic() + 5.0
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(marker.is_file(), "dockerd-rootless.sh was not launched")
            self.assertFalse(sock_path.exists())
            self.assertFalse(pid_path.exists())
            self.assertFalse(rootless_state.exists())

            # 2. Live daemon no-op: docker info succeeds -> keeps files and skips launch.
            marker.unlink()
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.bind(str(sock_path))
            sock.close()
            pid_path.write_text("12345\n")
            docker_stub.write_text("#!/bin/sh\nexit 0\n")

            res = subprocess.run([str(script)], env=env, capture_output=True, text=True)
            self.assertEqual(0, res.returncode, res.stderr)
            time.sleep(0.2)
            self.assertFalse(marker.exists(), "dockerd-rootless.sh launched despite live daemon")
            self.assertTrue(sock_path.is_socket())
            self.assertTrue(pid_path.is_file())

            # 3. Lock serialization: held start.lock prevents concurrent launch.
            if flock_bin:
                docker_stub.write_text("#!/bin/sh\nexit 1\n")
                lock_path = runtime_dir / "start.lock"
                with lock_path.open("w") as lock_file:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    try:
                        res = subprocess.run([str(script)], env=env, capture_output=True, text=True)
                        self.assertEqual(0, res.returncode, res.stderr)
                        time.sleep(0.2)
                        self.assertFalse(
                            marker.exists(), "dockerd-rootless.sh launched while lock was held"
                        )
                    finally:
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def test_mixins_start_rootless_docker(self):
        for rel in (
            pathlib.Path("antigravity-mixin") / "antigravity-mixin.yaml",
            pathlib.Path("junie-mixin") / "junie-mixin.yaml",
        ):
            content = (ROOT / rel).read_text()
            self.assertIn("mknod -m 0666 /dev/net/tun c 10 200", content)
            self.assertIn("/usr/local/bin/start-rootless-docker", content)

    def test_kit_dockerfile_and_agent_init_set_umask(self):
        dockerfile = (ROOT / "kit" / "kit.dockerfile").read_text()
        self.assertIn("umask 022", dockerfile)
        self.assertIn("/etc/profile.d/00-umask.sh", dockerfile)

        agent_init = (
            ROOT / "common-mixin" / "files" / "home" / ".local" / "bin" / "agent-init.sh"
        ).read_text()
        self.assertIn("umask 022", agent_init)


if __name__ == "__main__":
    unittest.main()
