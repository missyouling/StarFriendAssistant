"""Opt-in, one-shot Windows Task Scheduler integration for garden runs."""
import base64
import json
import msvcrt
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

TASK_RE = re.compile(r'^StarGarden_[0-9a-f]{24}$')
NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)

class ScheduleError(RuntimeError):
    pass

class FarmRunLock:
    def __init__(self, data):
        self.path = Path(data) / 'farm.lock'; self.file = None
    def __enter__(self):
        self.file = self.path.open('a+b')
        self.file.seek(0, os.SEEK_END)
        if self.file.tell() == 0: self.file.write(b'0'); self.file.flush()
        self.file.seek(0)
        try: msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            self.file.close(); self.file = None
            raise ScheduleError('已有其他种植任务正在运行，请勿同时启动。') from exc
        return self
    def __exit__(self, *args):
        if self.file:
            self.file.seek(0); msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
            self.file.close(); self.file = None

def job_path(data): return Path(data) / 'scheduled_job.json'

def read_job(data):
    path = job_path(data)
    if not path.exists(): return None
    try:
        job = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(job, dict) or not TASK_RE.fullmatch(str(job.get('task_name', ''))):
            raise ValueError('invalid task name')
        return job
    except (OSError, ValueError, TypeError) as exc:
        raise ScheduleError('计划任务配置无法读取，请检查 data/scheduled_job.json。') from exc

def write_job(data, job):
    temp = Path(data) / ('scheduled_job_' + uuid.uuid4().hex + '.tmp')
    temp.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding='utf-8')
    temp.replace(job_path(data))

def ps_quote(value): return "'" + str(value).replace("'", "''") + "'"

def powershell(script):
    encoded = base64.b64encode(script.encode('utf-16le')).decode('ascii')
    process = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded],
                             capture_output=True, text=True, errors='replace', timeout=40, creationflags=NO_WINDOW)
    if process.returncode:
        raise ScheduleError('Windows 计划任务操作失败：' + (process.stderr or process.stdout).strip()[-900:])

def invocation(root):
    root = Path(root)
    if getattr(sys, 'frozen', False):
        return str(Path(sys.executable).resolve()), '--scheduled-run'
    executable = Path(sys.executable).resolve()
    pythonw = executable.with_name('pythonw.exe')
    return str(pythonw if pythonw.exists() else executable), subprocess.list2cmdline([str(root / 'app.py'), '--scheduled-run'])

def register_task(job, root):
    name = str(job.get('task_name', ''))
    if not TASK_RE.fullmatch(name): raise ScheduleError('计划任务名称无效。')
    due = float(job['next_run_at'])
    if due <= time.time(): raise ScheduleError('计划启动时间已过，请重新设置。')
    executable, arguments = invocation(root)
    # All user-controlled strings are single-quoted and escaped; no shell is invoked.
    script = f"""$ErrorActionPreference='Stop'
$action=New-ScheduledTaskAction -Execute {ps_quote(executable)} -Argument {ps_quote(arguments)} -WorkingDirectory {ps_quote(Path(root).resolve())}
$at=[DateTimeOffset]::FromUnixTimeMilliseconds({int(due * 1000)}).LocalDateTime
$trigger=New-ScheduledTaskTrigger -Once -At $at
$principal=New-ScheduledTaskPrincipal -UserId ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
$settings=New-ScheduledTaskSettingsSet -StartWhenAvailable -WakeToRun -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 15)
Register-ScheduledTask -TaskName {ps_quote(name)} -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
"""
    powershell(script)

def arm_job(data, root, job, due):
    job = dict(job)
    if not job.get('task_name'): job['task_name'] = 'StarGarden_' + uuid.uuid4().hex[:24]
    if not TASK_RE.fullmatch(str(job['task_name'])): raise ScheduleError('计划任务名称无效。')
    job.update(version=1, status='arming', next_run_at=float(due))
    write_job(data, job)
    try:
        register_task(job, root)
    except Exception as exc:
        job.update(status='needs_attention', last_error=str(exc)); write_job(data, job)
        raise
    job['status'] = 'armed'; job.pop('last_error', None); write_job(data, job)
    return job

def cancel_job(data):
    job = read_job(data)
    if not job: return False
    job['status'] = 'cancelled'; write_job(data, job)
    script = f"""$ErrorActionPreference='Stop'
$task=Get-ScheduledTask -TaskName {ps_quote(job['task_name'])} -ErrorAction SilentlyContinue
if ($task) {{ Unregister-ScheduledTask -TaskName {ps_quote(job['task_name'])} -Confirm:$false }}
"""
    powershell(script)
    return True
