"""Windows Task Scheduler integration for garden runs and harvest reminders."""
import base64
from contextlib import suppress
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
HARVEST_REMINDER = 'harvest_reminder'
LOCK_PAUSE_REMINDER = 'phone_locked_task_paused'
REMINDER_START_WINDOW = 60

class ScheduleError(RuntimeError):
    pass

class ScheduleLockBusy(ScheduleError):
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
            raise ScheduleLockBusy('已有其他种植任务正在运行，请勿同时启动。') from exc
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
    try:
        temp.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding='utf-8')
        for attempt in range(4):
            try:
                temp.replace(job_path(data))
                return
            except PermissionError:
                # A concurrent status read or scanner can briefly hold a Windows file handle.
                if attempt == 3:
                    raise
                time.sleep(.05)
    finally:
        with suppress(OSError):
            temp.unlink(missing_ok=True)

def ps_quote(value): return "'" + str(value).replace("'", "''") + "'"

def powershell(script):
    encoded = base64.b64encode(script.encode('utf-16le')).decode('ascii')
    process = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded],
                             capture_output=True, text=True, errors='replace', timeout=40, creationflags=NO_WINDOW)
    if process.returncode:
        raise ScheduleError('Windows 计划任务操作失败：' + (process.stderr or process.stdout).strip()[-900:])

def invocation(root, option='--scheduled-run'):
    root = Path(root)
    if getattr(sys, 'frozen', False):
        return str(Path(sys.executable).resolve()), option
    executable = Path(sys.executable).resolve()
    pythonw = executable.with_name('pythonw.exe')
    return str(pythonw if pythonw.exists() else executable), subprocess.list2cmdline([str(root / 'app.py'), option])

def register_task(job, root):
    name = str(job.get('task_name', ''))
    if not TASK_RE.fullmatch(name): raise ScheduleError('计划任务名称无效。')
    due = float(job['next_run_at'])
    automatic = job.get('automatic') is True and job.get('kind') == HARVEST_REMINDER
    if automatic:
        trigger_at = float(job['trigger_at'])
    else:
        if due <= time.time():
            raise ScheduleError('计划启动时间已过，请重新设置。')
        trigger_at = due
    reminder = job.get('kind') in (HARVEST_REMINDER, LOCK_PAUSE_REMINDER)
    reminder_test = reminder and job.get('test_once') is True
    option = '--scheduled-run'
    if job.get('kind') == LOCK_PAUSE_REMINDER:
        option = '--lock-pause-push-test'
    elif reminder:
        option = ('--auto-harvest-reminder' if job.get('automatic') else
                  '--harvest-reminder-test' if reminder_test else '--harvest-reminder')
    executable, arguments = invocation(root, option)
    settings = ('-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries' if reminder
                else '-StartWhenAvailable -WakeToRun')
    triggers = f"""$at=[DateTimeOffset]::FromUnixTimeMilliseconds({int(trigger_at * 1000)}).LocalDateTime
$triggers=New-ScheduledTaskTrigger -Once -At $at"""
    interval = job.get('repeat_seconds') if reminder else None
    if interval is not None:
        if type(interval) is not int or not 6 <= interval <= 86400:
            raise ScheduleError('外出收获提醒的周期无效。')
        # Task Scheduler requires a repetition interval of at least one minute.
        # Stagger triggers for shorter crop cycles so each still meets that limit.
        phases = (59 + interval) // interval
        last_phase = 0 if reminder_test else phases - 1
        triggers = f"""$triggers=foreach ($phase in 0..{last_phase}) {{
    $at=[DateTimeOffset]::FromUnixTimeMilliseconds({int(trigger_at * 1000)} + $phase * {interval * 1000}).LocalDateTime
    $trigger=New-ScheduledTaskTrigger -Once -At $at -RepetitionInterval (New-TimeSpan -Seconds {interval * phases})
    $trigger.Repetition.StopAtDurationEnd=$false
    $trigger
}}"""
        if automatic and 'catch_up_at' in job:
            catch_up_at = int(job['catch_up_at'] * 1000)
            catch_up_cycle = (job['catch_up_at'] - due) // interval
            catch_up_end = int((due + catch_up_cycle * interval + min(REMINDER_START_WINDOW, interval)) * 1000)
            triggers += f"""
$catchUpAt=[DateTimeOffset]::FromUnixTimeMilliseconds({catch_up_at}).LocalDateTime
$catchUp=New-ScheduledTaskTrigger -Once -At $catchUpAt
$catchUp.EndBoundary=[DateTimeOffset]::FromUnixTimeMilliseconds({catch_up_end}).ToLocalTime().ToString('s')
$triggers = @($triggers) + $catchUp"""
    if automatic:
        settings += ' -StartWhenAvailable'
    if reminder and (interval is None or reminder_test):
        window = min(REMINDER_START_WINDOW, interval) if interval is not None else REMINDER_START_WINDOW
        end = int((due + window - int(reminder_test)) * 1000)
        triggers += f"\n$triggers.EndBoundary=[DateTimeOffset]::FromUnixTimeMilliseconds({end}).ToLocalTime().ToString('s')"
    # All user-controlled strings are single-quoted and escaped; no shell is invoked.
    script = f"""$ErrorActionPreference='Stop'
$action=New-ScheduledTaskAction -Execute {ps_quote(executable)} -Argument {ps_quote(arguments)} -WorkingDirectory {ps_quote(Path(root).resolve())}
{triggers}
$principal=New-ScheduledTaskPrincipal -UserId ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
$settings=New-ScheduledTaskSettingsSet {settings} -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 15)
Register-ScheduledTask -TaskName {ps_quote(name)} -Action $action -Trigger $triggers -Settings $settings -Principal $principal -Force | Out-Null
"""
    powershell(script)

def arm_job(data, root, job, due):
    job = dict(job)
    if not job.get('task_name') or job.get('status') == 'cancelled':
        job['task_name'] = 'StarGarden_' + uuid.uuid4().hex[:24]
    if not TASK_RE.fullmatch(str(job['task_name'])): raise ScheduleError('计划任务名称无效。')
    job.update(version=1, status='arming', next_run_at=float(due))
    write_job(data, job)
    try:
        register_task(job, root)
        if job.get('kind') in (HARVEST_REMINDER, LOCK_PAUSE_REMINDER) and due <= time.time():
            if job.get('test_once'):
                raise ScheduleError('设置期间已到测试时间，请重新测试。')
            if 'repeat_seconds' not in job:
                raise ScheduleError('设置期间已到预计成熟时间，请在手机上检查并手动收取。')
    except Exception as exc:
        job.update(status='needs_attention', last_error=str(exc)); write_job(data, job)
        raise
    job['status'] = 'armed'; job.pop('last_error', None); write_job(data, job)
    return job

def mark_job_cancelled(data):
    job = read_job(data)
    if job is None:
        return None
    job['status'] = 'cancelled'
    write_job(data, job)
    return job['task_name']


def unregister_job(name):
    if not TASK_RE.fullmatch(name):
        raise ScheduleError('计划任务名称无效。')
    script = f"""$ErrorActionPreference='Stop'
$task=Get-ScheduledTask -TaskName {ps_quote(name)} -ErrorAction SilentlyContinue
if ($task) {{ Unregister-ScheduledTask -TaskName {ps_quote(name)} -Confirm:$false }}
"""
    powershell(script)


def cancel_job(data):
    name = mark_job_cancelled(data)
    if name is None:
        return False
    unregister_job(name)
    return True
