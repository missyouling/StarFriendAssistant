"""Install and run the optional Windows vision model."""
import hashlib
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import threading
import time
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPException
from urllib.request import Request, urlopen
from zipfile import ZipFile


_MODEL_REPO = ('https://huggingface.co/ggml-org/Mage-VL-Cowork-GGUF/resolve/'
               'bd54c175044fb33eeb70fbb58242233c61f6a390/')
_FILES = (
    ('runtime.zip', 'https://github.com/ggml-org/llama.cpp/releases/download/b13043/'
     'llama-b13043-bin-win-cpu-x64.zip', 25633911,
     'cda6bd83045242f4d1490bc7ff7bf44720db61e71175d23a67c7a86cc5d57886'),
    ('model.gguf', _MODEL_REPO + 'Mage-VL-Cowork-Q4_K_M.gguf', 2716070080,
     '21bed9d46de020df340f94cb0a7090b8de7600b59ba9ce8a892f3df55c9a18da'),
    ('mmproj.gguf', _MODEL_REPO + 'mmproj-Mage-VL-Cowork-Q8_0.gguf', 354316160,
     '36e6269f4462e55b32744386685e00325a634fa6d5d485f9b91d59491810be21'),
)
_INSTALL_LOCK = threading.Lock()
_CHUNK = 32 * 1024 * 1024


def installation(data):
    return Path(data) / 'local-model' / 'mage-vl-cowork-b13043'


def installed(data):
    root = installation(data)
    try:
        return ((root / 'ready').is_file() and (root / 'bin' / 'llama-server.exe').is_file() and
                all((root / name).stat().st_size == total for name, _, total, _ in _FILES))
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
        total = sum(size for _, _, size, _ in _FILES)
        remaining = sum(max(0, size - max((p.stat().st_size for p in (root / name, root / (name + '.part'))
                                          if p.is_file()), default=0)) for name, _, size, _ in _FILES)
        if shutil.disk_usage(root).free < remaining + 128 * 1024 * 1024:
            raise OSError('磁盘可用空间不足。请释放空间后继续下载。')
        completed = 0
        last_percent = -1
        for name, url, size, digest in _FILES:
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
        with ZipFile(root / 'runtime.zip') as archive:
            for item in archive.infolist():
                name = Path(item.filename).name
                if name == 'llama-server.exe' or name.endswith('.dll') or name.startswith('LICENSE'):
                    with archive.open(item) as source, (target / name).open('wb') as output:
                        shutil.copyfileobj(source, output)
        if not (target / 'llama-server.exe').is_file():
            raise ValueError('模型运行组件不完整，请重试。')
        (root / 'ready').touch()


@contextmanager
def model_endpoint(data, stop, log, *, preview=False):
    if not installed(data):
        yield 8080, None
        return
    root = installation(data)
    with socket.socket() as channel:
        channel.bind(('127.0.0.1', 0))
        port = channel.getsockname()[1]
    key = secrets.token_hex(24)
    env = dict(os.environ, LLAMA_API_KEY=key)
    log('正在启动本地定位模型…')
    # A read-only comparison may run alongside a task. Never truncate its log.
    with (Path(os.devnull) if preview else root / 'server.log').open('wb') as trace:
        process = subprocess.Popen([
            str(root / 'bin' / 'llama-server.exe'), '-m', 'model.gguf', '--mmproj', 'mmproj.gguf',
            '--host', '127.0.0.1', '--port', str(port), '-c', '4096', '-ngl', '0',
            '--parallel', '1', '--no-repack', '-t', str(min(8, os.cpu_count() or 1)),
        ], cwd=root, env=env, stdout=trace, stderr=trace, stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        try:
            deadline = time.monotonic() + 35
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
            if preview:
                # End a pending HTTP request on close without touching another task's process.
                finished = threading.Event()

                def watch():
                    while not finished.wait(.15):
                        if stop.is_set():
                            if process.poll() is None:
                                try:
                                    process.terminate()
                                except OSError:
                                    pass
                            return

                threading.Thread(target=watch, daemon=True).start()
                try:
                    yield port, key
                finally:
                    finished.set()
            else:
                yield port, key
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
