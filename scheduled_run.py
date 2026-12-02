"""Run a single scheduled garden cycle, then register only the next one."""
import time
from contextlib import nullcontext
from scheduling import HARVEST_REMINDER, FarmRunLock, ScheduleError, arm_job, read_job, write_job
from farm import runner_next_check_seconds
from garden_control import run_scheduled_with_recovery, close_star_after_planting
from garden_alerts import failure_help

def execute_scheduled(data, root, make_runner, log, awake_context=None, alerts=None):
    runner = None
    try:
        with FarmRunLock(data):
            job = read_job(data)
            if not job or job.get('status') != 'armed' or job.get('kind') == HARVEST_REMINDER:
                log('定时任务未启用或已取消，本次不执行。'); return False
            if time.time() + 2 < float(job['next_run_at']):
                log('定时任务尚未到期，本次不执行。'); return False
            job['status'] = 'running'; write_job(data, job)
            try:
                log('定时任务开始：连接手机并检查星空页面。')
                runner = make_runner(job)
                with awake_context(runner, job) if awake_context else nullcontext():
                    _, planted = run_scheduled_with_recovery(runner, bool(job.get('auto_recover', False)), alerts)
                wait = runner_next_check_seconds(runner, planted)
                if planted and job.get('close_star_after_planting', False):
                    close_star_after_planting(runner.device, log,
                        bool(job.get('overlay_when_star_closed', False)))
                job = arm_job(data, root, job, time.time() + wait)
                if alerts: alerts.clear()
                log(f'本次定时任务结束，{wait:g} 秒后再次启动；任务名 {job["task_name"]}。')
                return True
            except Exception as exc:
                if runner is not None:
                    runner.diagnostic(str(exc))
                job['status'] = 'needs_attention'; job['last_error'] = str(exc); write_job(data, job)
                log('定时任务停止，需要人工检查：' + str(exc))
                if alerts:
                    alerts.warn('种植已暂停', failure_help(exc, job.get('address', '')))
                return False
    except (ScheduleError, KeyError, ValueError, OSError) as exc:
        log('定时任务无法启动：' + str(exc))
        return False
