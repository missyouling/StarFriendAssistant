"""Install and run the optional local vision model (Windows x64 / Linux arm64·x64)."""
import hashlib
import os
from pathlib import Path
import platform
import secrets
import shutil
import socket
import subprocess
import tarfile
import threading
import time
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPException
from urllib.request import Request, urlopen
from zipfile import ZipFile


_IS_WINDOWS = os.name == 'nt'
BINARY = 'llama-server.exe' if _IS_WINDOWS else 'llama-server'
MODEL_DIR_NAME = 'mage-vl-cowork-b13043'

_MODEL_REPO = ('https://huggingface.co/ggml-org/Mage-VL-Cowork-GGUF/resolve/'
               'bd54c175044fb33eeb70fbb58242233c61f6a390/')
_MODEL_FILES = (
    ('model.gguf', _MODEL_REPO + 'Mage-VL-Cowork-Q4_K_M.gguf', 2716070080,
     '21bed9d46de020df340f94cb0a7090b8de7600b59ba9ce8a892f3df55c9a18da'),
    ('mmproj.gguf', _MODEL_REPO + 'mmproj-Mage-VL-Cowork-Q8_0.gguf', 354316160,
     '36e6269f4462e55b32744386685e00325a634fa6d5d485f9b91d59491810be21'),
)
_RELEASE = 'https://github.com/ggml-org/llama.cpp/releases/download/b13043/'
_RUNTIMES = {
    # (系统, 架构) -> (存档文件名, 下载地址, 字节数, sha256)
    ('nt', 'amd64'): ('runtime.zip', _RELEASE + 'llama-b13043-bin-win-cpu-x64.zip', 25633911,
                      'cda6bd83045242f4d1490bc7ff7bf44720db61e71175d23a67c7a86cc5d57886'),
    ('linux', 'aarch64'): ('runtime.tar.gz', _RELEASE + 'llama-b13043-bin-ubuntu-arm64.tar.gz',
                           19359778, 'adc56570bb4c3dd67b8e604869694b5480804856b67578e34aff8d129f65d1dc'),
    ('linux', 'arm64'): ('runtime.tar.gz', _RELEASE + 'llama-b13043-bin-ubuntu-arm64.tar.gz',
                         19359778, 'adc56570bb4c3dd67b8e604869694b5480804856b67578e34aff8d129f65d1dc'),
    ('linux', 'x86_64'): ('runtime.tar.gz', _RELEASE + 'llama-b13043-bin-ubuntu-x64.tar.gz',
                          23819006, '97afa2b9ca26cbec258f5dccd9f1dc05a0d3ec2b498fef13df67a8ab12a16831'),
}
_INSTALL_LOCK = threading.Lock()
def _model_slots() -> int:
    try:
        return max(1, int(os.environ.get("SFA_LOCAL_MODEL_SLOTS", "3")))
    except ValueError:
        return 3


_MODEL_LOCK = threading.BoundedSemaphore(_model_slots())  # 一个模型进程约 4 GB，同一时间只允许一个任务用
_CHUNK = 32 * 1024 * 1024


def runtime_platform():
    """当前平台对应的运行组件；不支持的平台直接报清楚。"""
    key = ('nt' if _IS_WINDOWS else 'linux', platform.machine().lower())
    if key not in _RUNTIMES:
        raise OSError(f'本地模型暂不支持当前平台：{key[0]}/{key[1]}')
    return key


def files():
    """要下载的完整清单：运行组件 + 模型主体。"""
    return (_RUNTIMES[runtime_platform()],) + _MODEL_FILES


def installation(data):
    """模型安装位置。设置 SFA_LOCAL_MODEL_DIR 时全站共用一份，避免每个用户各下 3 GB。"""
    override = os.environ.get('SFA_LOCAL_MODEL_DIR')
    root = Path(override) if override else Path(data) / 'local-model'
    return root / MODEL_DIR_NAME


def installed(data):
    root = installation(data)
    try:
        return ((root / 'ready').is_file() and (root / 'bin' / BINARY).is_file() and
                all((root / name).stat().st_size == total for name, _, total, _ in files()))
    except OSError:
        return False


def download_file(path, url, size, digest, cancel, update):
    partial = path.with_suffix(path.suffix + '.part')
    if path.is_file() and path.stat().st_size == size:
        with path.open('rb') as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() == digest:
                update(size)
                return
        path.unlink()
    current = partial.stat().st_size if partial.exists() else 0
    if current > size:
        partial.unlink()
        current = 0
    while current < size:
        if cancel.is_set():
            raise InterruptedError('下载已暂停，可以继续下载。')
        end = min(current + _CHUNK, size) - 1
        request = Request(url, headers={'Range': f'bytes={current}-{end}', 'User-Agent': 'StarFriendAssistant'})
        with urlopen(request, timeout=30) as response:
            if response.status == 206:
                if response.headers.get('Content-Range') != f'bytes {current}-{end}/{size}':
                    raise ValueError('下载源返回的文件范围不匹配。')
            elif response.status == 200 and current == 0:
                end = size - 1
            else:
                raise ValueError('下载源无法续传，请重试。')
            with partial.open('ab') as output:
                while current <= end:
                    if cancel.is_set():
                        raise InterruptedError('下载已暂停，可以继续下载。')
                    block = response.read(min(1024 * 1024, end + 1 - current))
                    if not block:
                        raise OSError('下载中断，可以继续下载。')
                    output.write(block)
                    current += len(block)
                    update(current)
    with partial.open('rb') as stream:
        valid = hashlib.file_digest(stream, 'sha256').hexdigest() == digest
    if not valid:
        partial.unlink()
        raise ValueError('下载文件校验失败，请重新下载。')
    partial.replace(path)


def install(data, cancel, report):
    with _INSTALL_LOCK:
        if installed(data):
            return
        root = installation(data)
        root.mkdir(parents=True, exist_ok=True)
        plan = files()
        total = sum(size for _, _, size, _ in plan)
        remaining = sum(max(0, size - max((p.stat().st_size for p in (root / name, root / (name + '.part'))
                                          if p.is_file()), default=0)) for name, _, size, _ in plan)
        if shutil.disk_usage(root).free < remaining + 128 * 1024 * 1024:
            raise OSError('磁盘可用空间不足。请释放空间后继续下载。')
        completed = 0
        last_percent = -1
        for name, url, size, digest in plan:
            def progress(received):
                nonlocal last_percent
                percent = min(99, 100 * (completed + received) // total)
                if percent != last_percent:
                    last_percent = percent
                    report(f'下载本地模型 {percent}%')

            download_file(root / name, url, size, digest, cancel, progress)
            completed += size
        if cancel.is_set():
            raise InterruptedError('下载已暂停，可以继续下载。')
        report('正在安装本地模型…')
        target = root / 'bin'
        target.mkdir(exist_ok=True)
        archive_name = plan[0][0]
        if archive_name.endswith('.zip'):
            with ZipFile(root / archive_name) as archive:
                for item in archive.infolist():
                    name = Path(item.filename).name
                    if name == BINARY or name.endswith('.dll') or name.startswith('LICENSE'):
                        with archive.open(item) as source, (target / name).open('wb') as output:
                            shutil.copyfileobj(source, output)
        else:
            links = []
            with tarfile.open(root / archive_name) as archive:
                for item in archive.getmembers():
                    name = Path(item.name).name
                    if item.issym():
                        # llama.cpp 的 .so 有 libx.so → libx.so.1 → libx.so.1.1.1 的软链
                        if '.so' in name:
                            links.append((name, Path(item.linkname).name))
                        continue
                    if not item.isfile():
                        continue
                    if name == BINARY or '.so' in name or name.startswith('LICENSE'):
                        source = archive.extractfile(item)
                        with (target / name).open('wb') as output:
                            shutil.copyfileobj(source, output)
            for name, link_target in links:
                path = target / name
                if not path.exists():
                    os.symlink(link_target, path)
            binary = target / BINARY
            if binary.is_file():
                binary.chmod(0o755)
        if not (target / BINARY).is_file():
            raise ValueError('模型运行组件不完整，请重试。')
        (root / 'ready').touch()


@contextmanager
def model_endpoint(data, stop, log):
    if not installed(data):
        yield 8080, None
        return
    wait = float(os.environ.get('SFA_LOCAL_MODEL_WAIT', '90'))
    if not _MODEL_LOCK.acquire(timeout=max(1.0, wait)):
        raise OSError('本地模型并发已满，请稍后重试')
    try:
        with _running_endpoint(data, stop, log) as endpoint:
            yield endpoint
    finally:
        _MODEL_LOCK.release()


@contextmanager
def _running_endpoint(data, stop, log):
    root = installation(data)
    with socket.socket() as channel:
        channel.bind(('127.0.0.1', 0))
        port = channel.getsockname()[1]
    key = secrets.token_hex(24)
    env = dict(os.environ, LLAMA_API_KEY=key)
    log('正在启动本地作物栏模型…')
    command = [
        str(root / 'bin' / BINARY), '-m', 'model.gguf', '--mmproj', 'mmproj.gguf',
        '--host', '127.0.0.1', '--port', str(port), '-c', '4096', '-ngl', '0',
        '--parallel', '1', '-t', str(min(4, os.cpu_count() or 1)),
    ]
    if _IS_WINDOWS:
        command.insert(-2, '--no-repack')
    with (root / 'server.log').open('wb') as trace:
        process = subprocess.Popen(
            command, cwd=root, env=env, stdout=trace, stderr=trace, stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        try:
            # 2 核 ARM 服务器冷启动要 60 秒上下，Windows 本机 35 秒够了。
            boot_timeout = float(os.environ.get(
                'SFA_LOCAL_MODEL_BOOT', '45' if _IS_WINDOWS else '180'))
            deadline = time.monotonic() + boot_timeout
            while not stop.is_set() and process.poll() is None and time.monotonic() < deadline:
                connection = HTTPConnection('127.0.0.1', port, timeout=1)
                try:
                    connection.request('GET', '/v1/models', headers={'Authorization': 'Bearer ' + key})
                    reply = connection.getresponse()
                    if reply.status == 200:
                        break
                except (OSError, HTTPException):
                    pass
                finally:
                    connection.close()
                stop.wait(.25)
            else:
                raise OSError('本地模型启动失败，请检查本机可用内存，或在运行选项里重新下载模型。')
            yield port, key
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
