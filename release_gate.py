# Promote only a clean candidate ZIP with acceptance evidence for the exact same bytes.
import argparse
import hashlib
import json
import os
import re
import shutil
from pathlib import Path, PurePosixPath
from zipfile import BadZipFile, ZipFile

PREFIX = 'StarFriendAssistant/'
NAME = re.compile(r'StarFriendAssistant-v[0-9]+(?:\.[0-9]+)+-Windows-x64-candidate\.zip')
SHA = re.compile(r'[a-fA-F0-9]{64}')
STAGES = ('preflight', 'sow', 'game_countdown', 'harvest')
REQUIRED = {'StarFriendAssistant.exe', 'tools/hdc/hdc.exe', 'docs/发布验收.md'}


def sha256(path):
    with Path(path).open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def validate_evidence(evidence, digest):
    if not isinstance(evidence, dict) or evidence.get('schema') != 1:
        raise ValueError('验收记录的版本无效。')
    recorded = evidence.get('sha256')
    if not isinstance(recorded, str) or not SHA.fullmatch(recorded) or recorded.lower() != digest:
        raise ValueError('验收记录必须对应此候选 ZIP 的完整 SHA-256。')
    for key in ('offline_replay', 'pending_empty_batch', 'classic_1366x768_150pct'):
        if evidence.get(key) is not True:
            raise ValueError(f'缺少发布检查：{key}。')
    devices = evidence.get('devices')
    if not isinstance(devices, list) or len(devices) < 3:
        raise ValueError('至少需要三台实际鸿蒙手机的验收记录。')
    aliases, viewports, transports = set(), set(), set()
    no_wol = False
    for device in devices:
        if not isinstance(device, dict):
            raise ValueError('设备验收记录格式错误。')
        label, model, size, transport = (device.get(key) for key in ('device', 'model', 'size', 'transport'))
        if (not isinstance(label, str) or not label.strip() or label.strip().casefold() in aliases
                or not isinstance(model, str) or not model.strip() or not isinstance(size, list)
                or len(size) != 2 or any(type(n) is not int for n in size)
                or not 0 < size[0] < size[1] or transport not in ('usb', 'tcp')
                or type(device.get('wol_installed')) is not bool
                or device.get('clean_zip') is not True or device.get('empty_data') is not True
                or not all(device.get(stage) is True for stage in STAGES)):
            raise ValueError(f'设备 {label!r} 缺少干净包、空数据目录或完整游戏回执，或设备代号重复。')
        aliases.add(label.strip().casefold())
        viewports.add(tuple(size))
        transports.add(transport)
        no_wol |= not device['wol_installed']
    if len(viewports) < 2 or transports != {'usb', 'tcp'} or not no_wol:
        raise ValueError('需覆盖至少两种竖屏尺寸、USB 和无线、以及至少一台未装电脑唤醒的手机。')


def verify_archive(candidate):
    manifest_name = PREFIX + 'release-files.json'
    with ZipFile(candidate) as archive:
        entries = {}
        folded = set()
        for item in archive.infolist():
            raw = item.filename
            path = PurePosixPath(raw)
            if (not raw.startswith(PREFIX) or '\\' in raw or '..' in path.parts
                    or ':' in raw or (len(path.parts) > 1 and path.parts[1].casefold() == 'data')):
                raise ValueError(f'候选包包含不允许的路径：{raw}')
            if item.is_dir():
                continue
            if raw.casefold() in folded:
                raise ValueError('候选包包含重复文件。')
            folded.add(raw.casefold())
            entries[raw] = item
        manifest = json.loads(archive.read(manifest_name).decode('utf-8-sig'))
        if (not isinstance(manifest, dict) or manifest.get('product') != 'StarFriendAssistant'
                or manifest.get('schema') != 1 or not isinstance(manifest.get('files'), list)):
            raise ValueError('缺少有效文件校验清单。')
        expected = {}
        for entry in manifest['files']:
            path, digest = entry['path'], entry['sha256']
            if path in expected or not SHA.fullmatch(digest):
                raise ValueError('文件校验清单存在重复或无效记录。')
            expected[path] = digest.lower()
        if not REQUIRED <= expected.keys() or set(entries) != {manifest_name, *(PREFIX + key for key in expected)}:
            raise ValueError('ZIP 内容与构建清单不符。')
        for path, digest in expected.items():
            with archive.open(entries[PREFIX + path]) as stream:
                if hashlib.file_digest(stream, 'sha256').hexdigest() != digest:
                    raise ValueError(f'候选包文件校验失败：{path}')


def promote(candidate, evidence_path):
    candidate = Path(candidate)
    if not NAME.fullmatch(candidate.name):
        raise ValueError('请选择 package.ps1 生成的 -candidate.zip。')
    digest = sha256(candidate)
    validate_evidence(json.loads(Path(evidence_path).read_text(encoding='utf-8-sig')), digest)
    verify_archive(candidate)
    destination = candidate.with_name(candidate.name.replace('-candidate.zip', '.zip'))
    if destination.exists():
        raise FileExistsError(f'正式 ZIP 已存在，不覆盖：{destination}')
    # Stage a verified copy, then use a no-clobber publication.
    from tempfile import NamedTemporaryFile
    with NamedTemporaryFile(dir=candidate.parent, delete=False) as stream:
        staging = Path(stream.name)
    try:
        shutil.copyfile(candidate, staging)
        if sha256(staging) != digest:
            raise ValueError('候选包在核验过程中被修改。')
        if os.name == 'nt':
            staging.rename(destination)  # Windows rename fails if destination exists.
        else:
            os.link(staging, destination)
    finally:
        staging.unlink(missing_ok=True)
    return destination


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='核对跨设备证据并生成正式发布 ZIP')
    parser.add_argument('candidate')
    parser.add_argument('evidence')
    args = parser.parse_args()
    try:
        print(promote(args.candidate, args.evidence))
    except (OSError, ValueError, TypeError, KeyError, BadZipFile) as exc:
        parser.exit(1, f'发布门槛未通过：{exc}\n')
