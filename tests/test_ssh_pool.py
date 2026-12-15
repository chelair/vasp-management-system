"""SSH 通道隔离。连接工厂和 SFTP 用替身，协议测试只使用本地 socketpair。"""
import socket
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

import paramiko

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
import ssh


def client_stub(_server):
    client = Mock()
    client.get_transport.return_value.is_active.return_value = True
    client.open_sftp.return_value.get_channel.return_value.closed = False
    return client


class PoolTests(unittest.TestCase):
    def setUp(self):
        for name, value in (("_ssh_clients", {}), ("_ssh_exec_locks", {}),
                            ("_mock_enabled", lambda: False), ("ensure_pruner", Mock()),
                            ("_log_transfer", Mock()), ("load_servers", lambda: {})):
            self.enterContext(patch.object(ssh, name, value))
        self.connect = self.enterContext(patch.object(ssh, "_get_client", side_effect=client_stub))
        self.execute = self.enterContext(patch.object(ssh, "_execute", return_value={
            "exit_code": 0, "stdout": "ok", "stderr": ""}))
        self.local = Path(self.enterContext(tempfile.TemporaryDirectory())) / "sample"
        self.local.write_bytes(b"abc")

    def test_interactive_command_completes_during_three_busy_lanes(self):
        started = threading.Barrier(4, timeout=3)
        release = threading.Event()

        def pause(*args):
            started.wait()
            return release.wait(3)

        def execute(client, cmd, timeout):
            if cmd != "interactive":
                pause()
            return {"stdout": cmd}

        self.execute.side_effect = execute
        def factory(server):
            client = client_stub(server)
            client.open_sftp.return_value.put.side_effect = pause
            return client

        self.connect.side_effect = factory
        with ThreadPoolExecutor(3) as pool:
            upload = pool.submit(ssh.upload_file, "s", str(self.local), "x")
            inspection = pool.submit(ssh.run_remote, "s", "inspect", lane="inspection")
            analysis = pool.submit(ssh.run_remote, "s", "pdos", lane="analysis")
            try:
                started.wait()
                self.assertEqual(ssh.run_remote("s", "interactive", timeout=1)["stdout"], "interactive")
                self.assertTrue(all(not f.done() for f in (upload, inspection, analysis)))
            finally:
                release.set()
            self.assertTrue(upload.result())
            self.assertEqual(analysis.result()["stdout"], "pdos")
            self.assertEqual(inspection.result()["stdout"], "inspect")
        self.assertEqual(self.connect.call_count, 4)

    def test_busy_lane_not_pruned_or_pinged_and_wait_is_bounded(self):
        with ssh._connection("s", "interactive", 1) as entry:
            entry["last_used"] = 0
            ssh._prune_idle_clients()
            entry["client"].close.assert_not_called()
            self.assertIsNone(ssh.ping("s", skip_busy=True))
            with self.assertRaisesRegex(TimeoutError, "尚未执行"):
                ssh.run_remote("s", "blocked", timeout=.02)
            self.execute.assert_not_called()
            ssh.run_remote("another", "independent")
        entry["last_used"] = 0
        ssh._prune_idle_clients()
        entry["client"].close.assert_called_once()
        self.assertEqual(ssh.get_pool_status()["server"], "another")

    def test_failure_only_drops_one_lane_no_replay(self):
        ssh.ping("s")
        ok = self.execute.return_value
        self.execute.side_effect = [TimeoutError(), ok, ok]
        with self.assertRaises(TimeoutError):
            ssh.run_remote("s", "inspect", lane="inspection")
        self.assertEqual(self.execute.call_count, 2)
        ssh.run_remote("s", "inspect", lane="inspection")
        ssh.run_remote("s", "query")
        self.assertEqual(self.connect.call_count, 3)
        self.assertIsNotNone(ssh.get_pool_status()["latencyMs"])

    def test_transfer_reuse_missing_file_progress_and_dedicated(self):
        small, large = client_stub("s"), client_stub("s")
        self.connect.side_effect = [small, large]
        sftp = small.open_sftp.return_value
        sftp.stat.side_effect = [FileNotFoundError(), Mock(st_size=3), Mock(st_size=50)]
        large.open_sftp.return_value.get.side_effect = lambda *a, callback: callback(15, 50)
        progress = Mock()
        with patch.object(ssh, "_dedicated_transfer_bytes", return_value=10):
            ssh.upload_file("s", str(self.local), "x", timeout=17)
            self.assertFalse(ssh.download_file("s", "missing", str(self.local)))
            self.assertTrue(ssh.download_file("s", "x", str(self.local)))
            self.assertTrue(ssh.download_file("s", "big", str(self.local), 90, progress))
        progress.assert_called_once_with(15, 50)
        small.open_sftp.assert_called_once()
        sftp.get_channel.return_value.settimeout.assert_any_call(17)
        large.open_sftp.return_value.get_channel.return_value.settimeout.assert_called_with(90)
        large.close.assert_called_once()
        small.close.assert_not_called()

    def test_closed_sftp_reopens_and_timeout_discards_connection(self):
        client = client_stub("s")
        self.connect.side_effect = [client, client_stub("s")]
        ssh.upload_file("s", str(self.local), "x")
        sftp = client.open_sftp.return_value
        sftp.get_channel.return_value.closed = True
        sftp.put.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            ssh.upload_file("s", str(self.local), "x")
        self.assertEqual(client.open_sftp.call_count, 2)
        client.close.assert_called_once()
        ssh.upload_file("s", str(self.local), "x")
        self.assertEqual(self.connect.call_count, 2)

    def test_dedicated_command_does_not_reuse_pool(self):
        dedicated = client_stub("s")
        self.connect.side_effect = [client_stub("s"), dedicated]
        ssh.mkdir_remote("s", "dir")
        ssh.run_remote("s", "long", dedicated=True)
        dedicated.close.assert_called_once()
        self.assertEqual(list(ssh._ssh_clients), [("s", "transfer")])


class LocalServer(paramiko.ServerInterface):
    def check_auth_none(self, username):
        return paramiko.AUTH_SUCCESSFUL

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED

    def check_channel_exec_request(self, channel, command):
        self.command = command
        self.requested.set()
        return True


class OutputTests(unittest.TestCase):
    def test_large_stderr_and_stdout_across_small_window(self):
        left, right = socket.socketpair()
        server = paramiko.Transport(left)
        self.addCleanup(server.close)
        server.add_server_key(paramiko.RSAKey.generate(2048))
        handler = LocalServer()
        handler.requested = threading.Event()
        server.start_server(event=threading.Event(), server=handler)
        client = paramiko.SSHClient()
        self.addCleanup(client.close)
        transport = client._transport = paramiko.Transport(right, default_window_size=32768)
        transport.start_client(timeout=3)
        transport.auth_none("fixture")
        data = b"a" * 262144

        def write():
            channel = server.accept(3)
            self.assertTrue(handler.requested.wait(3))
            channel.settimeout(3)
            channel.sendall_stderr(data)
            channel.sendall(data)
            channel.send_exit_status(7)
            channel.close()

        with ThreadPoolExecutor(1) as pool:
            writer = pool.submit(write)
            result = ssh._execute(client, "中文", 5)
            writer.result()
        self.assertEqual(handler.command, "中文".encode())
        self.assertEqual(result, {"stdout": data.decode(), "stderr": data.decode(), "exit_code": 7})

    def test_unresponsive_command_request_is_closed_once(self):
        client = Mock()
        closed = threading.Event()
        client.close.side_effect = closed.set

        def stuck(*a, **kw):
            closed.wait(2)
            raise EOFError()

        client.exec_command.side_effect = stuck
        with self.assertRaisesRegex(TimeoutError, "远端结果待核对"):
            ssh._execute(client, "command", .03)
        client.exec_command.assert_called_once()
        client.close.assert_called_once()
