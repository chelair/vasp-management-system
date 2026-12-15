"""远程操作封装（Paramiko）：执行命令 / 上传 / 下载 / 递归建目录 + 常驻连接池。

支持本地模拟模式（环境变量 VASP_SSH_MOCK=1，模拟根目录 VASP_MOCK_REMOTE_ROOT，
默认 data/mock_remote）：远程路径按原样映射到模拟根目录下的本地文件，
`python3 <script> <in> <out>` 命令改为本地 Python 执行，便于离线测试巡检流程。

每台服务器按交互、巡检、分析、传输分别按需复用连接，同类操作串行。
仅交互连接做应用层保活，其他连接空闲 5 分钟回收。大文件和显式专用命令仍单开。
"""

import os
import logging
from contextlib import contextmanager
import base64
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Literal, Optional, Tuple

from config import DATA_DIR, load_servers

#: 大文件传输阈值（MB）：超过就走**一次性专用连接**（见 `download_file`）。
#: 200MB 级的 CHGCAR_diff 若占着常驻池的串行锁，同一服务器的巡检 / bjobs / 提交
#: 都会排队等它 —— 2026-10-14 用户口径"单开"。
#: 可用 `data/config/settings.json: dedicated_transfer_mb` 覆盖（0 = 全部走池）。
DEDICATED_TRANSFER_DEFAULT_MB = 32

# ---------- 常驻连接池 ----------

_ssh_lock = threading.RLock()
_Key = Tuple[str, str]
_CommandLane = Literal["interactive", "inspection", "analysis"]
_log = logging.getLogger(__name__)
_ssh_clients: Dict[_Key, Dict[str, Any]] = {}
_ssh_exec_locks: Dict[_Key, threading.Lock] = {}
_pruner_started = False

IDLE_TIMEOUT_SECONDS = 300
KEEPALIVE_SECONDS = 30
KEEPALIVE_PING_SECONDS = 60  # 应用层保活间隔（echo ok 实测延迟）
CONNECT_RETRIES = 3
CONNECT_RETRY_DELAY = 2.0  # 秒，按尝试次数递增（2s / 4s）


def _mock_enabled() -> bool:
    return os.environ.get("VASP_SSH_MOCK", "0").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _mock_root() -> Path:
    return Path(
        os.environ.get("VASP_MOCK_REMOTE_ROOT", str(DATA_DIR / "mock_remote"))
    )


def mock_enabled() -> bool:
    """是否处于本地模拟模式（VASP_SSH_MOCK=1）。"""
    return _mock_enabled()


def mock_local_path(remote_path: str) -> Path:
    """模拟模式下远程绝对路径对应的本地路径（非 mock 模式调用无意义）。"""
    return _local_path(remote_path)


def _local_path(remote_path: str) -> Path:
    """模拟模式下把远程绝对路径映射为本地路径。"""
    return _mock_root() / str(remote_path).lstrip("/")


#: 模拟模式下支持 `echo <base64> | base64 -d | bash`（提交/续算/建 NEB 等都用它）
_MOCK_B64_BASH = re.compile(r"echo\s+([A-Za-z0-9+/=]+)\s*\|\s*base64\s+-d\s*\|\s*bash")


def _mock_shell_prefixes() -> list:
    """模拟模式下需要重写的远程绝对路径前缀（按长度倒序匹配）。"""
    prefixes = set()
    for cfg in load_servers().values():
        for key in ("remote_base", "home", "root", "scratch_root"):
            value = str((cfg or {}).get(key) or "").strip()
            if value.startswith("/") and value != "/":
                prefixes.add(value.rstrip("/"))
    # 脚本里按绝对路径调用的公共工具目录
    prefixes.update(
        {
            "/data/gpfs03/mdye/VTST",
            "/data/gpfs03/mdye/projects/potcar",
            "/opt/ibm/lsfsuite",
        }
    )
    return sorted(prefixes, key=len, reverse=True)


def _mock_rewrite_paths(text: str) -> str:
    """把脚本里的远程绝对路径重写到模拟根目录，让 bash 脚本能本地跑起来。

    必须**单遍替换**（前缀按长度倒序进正则的 alternation）：否则先替换长前缀后，
    短前缀（如 `home` = `/data/gpfs03/mdye`）会把刚写好的模拟根路径再包一层。
    """
    root = str(_mock_root())
    prefixes = _mock_shell_prefixes()
    if not prefixes:
        return text
    pattern = re.compile("|".join(re.escape(prefix) for prefix in prefixes))
    return pattern.sub(lambda m: root + m.group(0), text)


def _mock_run(command: str, timeout: int) -> Dict[str, Any]:
    """模拟模式执行：python 脚本直跑；base64 bash 脚本重写路径后本地 bash 执行。

    - `python3 <脚本> <参数…>`：脚本与参数按模拟根映射后由当前解释器执行（原有行为）；
    - `echo <b64> | base64 -d | bash`：解码 → 路径重写 → `bash` 执行，工作目录为模拟根，
      并把 `<模拟根>/_mock_bin` 放进 PATH（测试可放 bsub 等打桩脚本）；
    - 其他命令一律返回"不支持的远程命令"。
    """
    parts = command.strip().split()
    if parts and parts[0] in ("python3", "python"):
        script = _local_path(parts[1])
        args = [_local_path(part) for part in parts[2:]]
        try:
            proc = subprocess.run(
                [sys.executable, str(script), *[str(a) for a in args]],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return {"stdout": "", "stderr": f"mock timeout（{timeout}s）", "exit_code": 1}
        return {
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "exit_code": proc.returncode,
        }

    match = _MOCK_B64_BASH.search(command)
    if match:
        try:
            script = base64.b64decode(match.group(1)).decode("utf-8")
        except Exception as e:  # noqa: BLE001
            return {"stdout": "", "stderr": f"mock: base64 解码失败：{e}", "exit_code": 1}
        script = _mock_rewrite_paths(script)
        root = _mock_root()
        shim = root / "_mock_bin"
        shim.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env["PATH"] = f"{shim}:{env.get('PATH', '')}"
        env["VASP_SSH_MOCK"] = "1"
        try:
            proc = subprocess.run(
                ["bash", "-c", script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                cwd=str(root),
                env=env,
            )
        except subprocess.TimeoutExpired:
            return {"stdout": "", "stderr": f"mock timeout（{timeout}s）", "exit_code": 1}
        return {
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "exit_code": proc.returncode,
        }

    return {"stdout": "", "stderr": "mock: 不支持的远程命令", "exit_code": 1}


def _get_client(server_name: str):
    """建立 Paramiko SSH 连接（密钥认证优先，配置了 password 则用密码）。"""
    servers = load_servers()
    cfg = servers.get(server_name)
    if cfg is None:
        raise ValueError(f"服务器 '{server_name}' 未在 servers.json 中配置")
    try:
        import paramiko
    except ImportError:
        raise RuntimeError("缺少依赖 paramiko，请运行：pip install -r requirements.txt")

    connect_kwargs = dict(
        hostname=cfg["host"],
        port=int(cfg.get("port", 22)),
        username=cfg["user"],
        timeout=10,
        banner_timeout=10,
        auth_timeout=30,
    )
    if cfg.get("password"):
        connect_kwargs["password"] = str(cfg["password"])
    else:
        connect_kwargs["key_filename"] = os.path.expanduser(
            cfg.get("key_path", "~/.ssh/id_rsa")
        )
    # 瞬时网络故障（DNS 解析失败 / 连接超时）自动重试，避免巡检一次抖动就失败
    last_err: Exception = RuntimeError("SSH 连接失败")
    for attempt in range(1, CONNECT_RETRIES + 1):
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            client.connect(**connect_kwargs)
            return client
        except Exception as e:  # noqa: BLE001 - 所有连接类错误都可重试
            last_err = e
            try:
                client.close()
            except Exception:
                pass
            if attempt < CONNECT_RETRIES:
                time.sleep(CONNECT_RETRY_DELAY * attempt)
    raise last_err


def _exec_lock(key: _Key) -> threading.Lock:
    with _ssh_lock:
        return _ssh_exec_locks.setdefault(key, threading.Lock())


def _client_active(client) -> bool:
    transport = client.get_transport()
    return bool(transport and transport.is_active())


def _drop_client(key: _Key) -> None:
    with _ssh_lock:
        entry = _ssh_clients.pop(key, None)
    if entry:
        try:
            entry["client"].close()
        except Exception:
            _log.warning("SSH 连接清理失败 server=%s lane=%s", *key)


@contextmanager
def _connection(server: str, lane: str, timeout: float, *, skip_busy=False):
    """全局锁只保护池数据，执行锁从建立连接一直持有到本次操作结束。"""
    key = (server, lane)
    lock = _exec_lock(key)
    start = time.monotonic()
    if not lock.acquire(timeout=0 if skip_busy else timeout):
        if skip_busy:
            yield None
            return
        raise TimeoutError(f"等待 {lane} SSH 连接超时，尚未执行远端操作")
    acquired = time.monotonic()
    try:
        with _ssh_lock:
            entry = _ssh_clients.get(key)
        if not entry or not _client_active(entry["client"]):
            _drop_client(key)
            client = _get_client(server)
            try:
                client.get_transport().set_keepalive(KEEPALIVE_SECONDS)
            except Exception:
                client.close()
                raise
            entry = {"client": client, "last_used": time.time()}
            with _ssh_lock:
                _ssh_clients[key] = entry
        try:
            yield entry
        except Exception:
            _drop_client(key)
            raise
        with _ssh_lock:
            entry["last_used"] = time.time()
    finally:
        lock.release()
        wait = acquired - start
        elapsed = time.monotonic() - acquired
        if wait >= 1 or elapsed >= 10:
            _log.warning("SSH server=%s lane=%s wait=%.2fs occupied=%.2fs",
                         server, lane, wait, elapsed)


def _prune_idle_clients() -> None:
    with _ssh_lock:
        keys = list(_ssh_clients)
    for key in keys:
        lock = _exec_lock(key)
        if not lock.acquire(blocking=False):
            continue
        try:
            with _ssh_lock:
                entry = _ssh_clients.get(key)
            if entry and time.time() - entry["last_used"] > IDLE_TIMEOUT_SECONDS:
                _drop_client(key)
        finally:
            lock.release()


def ping(server_name: str, *, skip_busy=False) -> Optional[int]:
    """心跳不排队，手动测试等待连接就绪后才开始计时。"""
    ensure_pruner()
    with _connection(server_name, "interactive", 30, skip_busy=skip_busy) as entry:
        if entry is None:
            return None
        start = time.perf_counter()
        result = _execute(entry["client"], "echo ok", 30)
        latency = round((time.perf_counter() - start) * 1000)
        if result["exit_code"] != 0:
            raise RuntimeError(result["stderr"] or result["stdout"] or "SSH 测试失败")
        with _ssh_lock:
            entry.update(latency_ms=latency, latency_at=time.time())
        return latency


def _background_loop() -> None:
    while True:
        time.sleep(KEEPALIVE_PING_SECONDS)
        with _ssh_lock:
            names = [server for server, lane in _ssh_clients if lane == "interactive"]
        for name in names:
            try:
                ping(name, skip_busy=True)
            except Exception:
                _log.warning("SSH 心跳失败 server=%s", name)
        _prune_idle_clients()


def ensure_pruner() -> None:
    """确保后台维护线程只启动一次（定时保活 + 空闲回收）。"""
    global _pruner_started
    with _ssh_lock:
        if _pruner_started:
            return
        _pruner_started = True
    threading.Thread(target=_background_loop, daemon=True).start()


def warmup_connection(server_name: str) -> None:
    """系统启动时后台预热常驻连接（失败静默，后续操作按需重连）。"""
    if _mock_enabled():
        return
    try:
        ping(server_name)
        print(f"[ssh] 常驻连接已建立：{server_name}")
    except Exception as e:  # noqa: BLE001 - 启动预热失败不阻塞系统
        print(f"[ssh] 预热连接失败 {server_name}：{e}")


def get_pool_status() -> Dict[str, Any]:
    """连接池状态（顶栏真实连接指示用）。"""
    if _mock_enabled():
        servers = load_servers()
        first = next(iter(servers), "")
        cfg = servers.get(first, {})
        return {
            "connected": True,
            "mock": True,
            "server": first or None,
            "host": cfg.get("host"),
            "user": cfg.get("user"),
            "lastUsedAt": None,
            "idleSeconds": None,
            "latencyMs": None,
            "latencyAt": None,
        }
    with _ssh_lock:
        entries = list(_ssh_clients.items())
    # 优先展示可交互连接，后台连接仍可作为在线状态的依据。
    entries.sort(key=lambda item: item[0][1] != "interactive")
    for (name, _lane), entry in entries:
        if _client_active(entry["client"]):
            last_used = entry.get("last_used")
            cfg = load_servers().get(name, {})
            return {
                "connected": True,
                "mock": False,
                "server": name,
                "host": cfg.get("host"),
                "user": cfg.get("user"),
                "lastUsedAt": (
                    datetime.fromtimestamp(last_used).isoformat(timespec="seconds")
                    if last_used
                    else None
                ),
                "idleSeconds": round(time.time() - last_used, 1) if last_used else None,
                "latencyMs": entry.get("latency_ms"),
                "latencyAt": (
                    datetime.fromtimestamp(entry["latency_at"]).isoformat(
                        timespec="seconds"
                    )
                    if entry.get("latency_at")
                    else None
                ),
            }
    return {
        "connected": False,
        "mock": False,
        "server": None,
        "host": None,
        "user": None,
        "lastUsedAt": None,
        "idleSeconds": None,
        "latencyMs": None,
        "latencyAt": None,
    }


@contextmanager
def _deadline(client, timeout):
    # Paramiko 的 exec 请求确认和退出状态等待没有总超时。超时只关闭本次独占的连接。
    expired = threading.Event()

    def abort():
        expired.set()
        client.close()

    timer = threading.Timer(timeout, abort)
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()
        timer.join()
        if expired.is_set():
            raise TimeoutError(f"SSH 操作超过 {timeout} 秒，远端结果待核对")


def _execute(client, command: str, timeout: int) -> Dict[str, Any]:
    with _deadline(client, timeout):
        _stdin, stdout, _stderr = client.exec_command(command.encode("utf-8"), timeout=timeout)
        channel = stdout.channel
        out, err = bytearray(), bytearray()
        try:
            # 两条流共享窗口。先等退出码或单独读完一条流都会卡住大输出。
            while True:
                if channel.recv_ready():
                    out.extend(channel.recv(65536))
                if channel.recv_stderr_ready():
                    err.extend(channel.recv_stderr(65536))
                if channel.recv_ready() or channel.recv_stderr_ready():
                    continue
                if channel.closed or (channel.eof_received and channel.exit_status_ready()):
                    # EOF 可能在上次检查就绪状态后才到达。
                    if not channel.recv_ready() and not channel.recv_stderr_ready():
                        break
                time.sleep(0.01)
            code = channel.recv_exit_status()
            return {"stdout": out.decode("utf-8", "replace"),
                    "stderr": err.decode("utf-8", "replace"), "exit_code": code}
        finally:
            channel.close()


def run_remote(
    server_name: str, command: str, timeout: int = 30, dedicated: bool = False,
    *, lane: _CommandLane = "interactive",
) -> Dict[str, object]:
    """默认交互连接，巡检和分析单独排队。既有 dedicated 命令仍用一次性连接。"""
    if _mock_enabled():
        return _mock_run(command, timeout)
    if dedicated:
        client = _get_client(server_name)
        try:
            return _execute(client, command, timeout)
        finally:
            client.close()
    ensure_pruner()
    with _connection(server_name, lane, timeout) as entry:
        return _execute(entry["client"], command, timeout)


def _sftp(entry, timeout):
    # 复用同一传输连接上的 SFTP 子系统。长文件只限制无数据等待时间。
    sftp = entry.get("sftp")
    if sftp is None or sftp.get_channel().closed:
        with _deadline(entry["client"], timeout):
            sftp = entry["client"].open_sftp()
        entry["sftp"] = sftp
    sftp.get_channel().settimeout(timeout)
    return sftp


def upload_file(
    server_name: str, local_path: str, remote_path: str, timeout: int = 60
) -> bool:
    """上传本地文件到远程路径，失败时抛出异常。"""
    local = Path(local_path)
    if not local.is_file():
        raise FileNotFoundError(f"本地文件不存在：{local_path}")
    if _mock_enabled():
        target = _local_path(remote_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(local, target)
        return True

    ensure_pruner()
    with _connection(server_name, "transfer", timeout) as entry:
        _sftp(entry, timeout).put(str(local), remote_path)
        return True


def _dedicated_transfer_bytes() -> int:
    """专用连接阈值（字节）：`settings.json: dedicated_transfer_mb` 可覆盖，0 = 关闭。"""
    try:
        from config import load_settings

        value = load_settings().get("dedicated_transfer_mb", DEDICATED_TRANSFER_DEFAULT_MB)
        return max(0, int(float(value) * 1024 * 1024))
    except Exception:  # noqa: BLE001 - 配置读不到就用默认
        return DEDICATED_TRANSFER_DEFAULT_MB * 1024 * 1024


def _log_transfer(
    server_name: str, remote_path: str, size: int, *, dedicated: bool, elapsed: float
) -> None:
    """大文件传输台账（`data/ssh_transfer.log`）：排查"谁占着连接 / 走了哪条通道"。"""
    try:
        path = DATA_DIR / "ssh_transfer.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(
                f"{datetime.now().isoformat(timespec='seconds')} server={server_name} "
                f"bytes={size} dedicated={'yes' if dedicated else 'no'} "
                f"elapsed={elapsed:.1f}s path={remote_path}\n"
            )
    except OSError:
        pass


def _sftp_get(sftp, remote_path: str, local: Path, size: int, progress_cb=None) -> None:
    """一次 SFTP 下载（带可选进度回调）。"""
    if progress_cb is None:
        sftp.get(remote_path, str(local))
        return

    def _cb(transferred: int, _total: int) -> None:
        try:
            progress_cb(int(transferred), size)
        except Exception:  # noqa: BLE001 - 进度回调不影响下载
            pass

    sftp.get(remote_path, str(local), callback=_cb)


def _download_dedicated(
    server_name: str, remote_path: str, local: Path, size: int, timeout: int, progress_cb=None
) -> bool:
    """大文件：用**一次性专用连接**回传，常驻池的连接与串行锁都不参与。"""
    started = time.time()
    client = None
    try:
        client = _get_client(server_name)
        sftp = _sftp({"client": client}, timeout)
        try:
            _sftp_get(sftp, remote_path, local, size, progress_cb)
        finally:
            try:
                sftp.close()
            except Exception:  # noqa: BLE001
                pass
        return True
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass
        _log_transfer(
            server_name, remote_path, size, dedicated=True, elapsed=time.time() - started
        )


def download_file(
    server_name: str,
    remote_path: str,
    local_path: str,
    timeout: int = 60,
    progress_cb: "Optional[Callable[[int, int], None]]" = None,
) -> bool:
    """下载远程文件到本地；远程不存在/为空或失败时返回 False。

    `progress_cb(transferred, total)` 可选：大文件（CHGCAR 200MB+）回传时上报进度，
    供前端轮询展示（2026-10-14 差分电荷链路）。回调里的异常一律吞掉，不影响下载。

    **大文件走专用连接**（2026-10-14 用户口径"单开"）：先借池连接 stat 一次拿大小，
    超过 `dedicated_transfer_mb`（默认 32MB，见 settings.json）就**松开池锁**，
    另开一次性连接搬 —— 否则 200MB 回传的几分钟里，同一服务器的巡检 / bjobs /
    提交全部在池锁上排队。大小阈值内仍走常驻连接（省一次握手）。
    """
    local = Path(local_path)
    local.parent.mkdir(parents=True, exist_ok=True)
    if _mock_enabled():
        src = _local_path(remote_path)
        if src.is_file() and src.stat().st_size > 0:
            shutil.copy2(src, local)
            if progress_cb is not None:
                try:
                    progress_cb(local.stat().st_size, local.stat().st_size)
                except Exception:  # noqa: BLE001 - 进度回调不影响下载
                    pass
            return True
        return False

    ensure_pruner()
    threshold = _dedicated_transfer_bytes()
    with _connection(server_name, "transfer", timeout) as entry:
        sftp = _sftp(entry, timeout)
        try:
            size = int(sftp.stat(remote_path).st_size)
            if size <= 0:
                return False
            if not threshold or size < threshold:
                started = time.monotonic()
                _sftp_get(sftp, remote_path, local, size, progress_cb)
                _log_transfer(server_name, remote_path, size, dedicated=False,
                              elapsed=time.monotonic() - started)
                return True
        except FileNotFoundError:
            return False
    # 池锁已释放：大文件在专用连接上慢慢搬，不挡别的功能
    return _download_dedicated(server_name, remote_path, local, size, timeout, progress_cb)


def mkdir_remote(server_name: str, remote_path: str, timeout: int = 30) -> None:
    """在远程服务器递归创建目录（mkdir -p），失败时抛出异常。"""
    if _mock_enabled():
        _local_path(remote_path).mkdir(parents=True, exist_ok=True)
        return

    ensure_pruner()
    with _connection(server_name, "transfer", timeout) as entry:
        result = _execute(entry["client"], f"mkdir -p '{remote_path}'", timeout)
        if result["exit_code"] != 0:
            detail = result["stderr"] or result["stdout"]
            raise RuntimeError(f"远程创建目录失败 {remote_path}：{detail.strip() or result['exit_code']}")
