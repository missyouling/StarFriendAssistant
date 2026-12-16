"""Pure presentation for the roster. Never reads the phone or changes scheduling."""
from datetime import datetime
import math


def local_time(value):
    return datetime.fromtimestamp(value).strftime('%m-%d %H:%M:%S')


def observation_label(row):
    if row.observed_at is None:
        return '尚无本作物的观察记录'
    relation = {'target': '目标作物', 'other': '非目标作物'}.get(row.crop_match, '作物未识别')
    if row.crop_match == 'other' and row.observed_crop:
        relation += '：' + row.observed_crop
    stage = {'growing': '成长期', 'seedling': '幼苗期', 'mature': '成熟样本'}.get(row.growth_stage, '阶段未识别')
    scissors = '剪刀未识别' if row.visible_scissors is None else f'{row.visible_scissors} 把剪刀'
    return f'{relation} · {stage} · {scissors}'


def roster_view(snapshot, runtime, selected='all', *, now):
    """Actual round order is authoritative; candidates are explicitly a forecast."""
    runtime = runtime or {}
    active = bool(runtime.get('round_active'))
    current = runtime.get('current_id') or ''
    ids = list(dict.fromkeys(([current] if current else []) + list(runtime.get('ordered_pending_ids') or ()))) if active else []
    by_id = {row.account: row for row in snapshot}
    actual = [by_id[account] for account in ids if account in by_id]
    preview = [row for row in snapshot if row.status in ('ready', 'priority')]
    groups = {
        'actual': actual,
        'preview': preview,
        'waiting': [row for row in snapshot if row.status == 'waiting'],
        'pending': [row for row in snapshot if row.status == 'pending'],
        'all': list(snapshot),
    }
    labels = {'ready': '可列入下轮', 'priority': '已到期·优先复访', 'waiting': '等待复访',
              'pending': '采集结果待确认', 'unverified': '未验证手机', 'select_crop': '未选具体作物'}
    result = []
    for row in groups.get(selected, groups['all']):
        state = labels[row.status]
        if selected in ('actual', 'all') and active and row.account == current:
            state = '当前处理'
        elif selected in ('actual', 'all') and active and row.account in ids:
            if row.status in ('ready', 'priority'):
                state = '待访问' + ('（优先）' if row.status == 'priority' else '')
            state = f'本轮 #{ids.index(row.account) + (0 if current else 1)} · {state}'
        when = local_time(row.available_at) if row.available_at is not None else '无等待限制' if row.status in ('ready', 'priority') else '—'
        if row.available_at is not None:
            seconds = max(0, math.ceil(row.available_at - now))
            when += f'（还有 {seconds // 60}分{seconds % 60}秒）' if seconds else '（已到期）'
        reason = ('有未结清采集记录；本日不补点' if row.status == 'pending' else
                  '观察时间 + 成长期复访间隔；不是成熟倒计时' if row.delay_source == 'growth_observation' else
                  '采后复访间隔（策略估算）' if row.delay_source == 'estimated_cycle' else
                  '上次已采集' if row.outcome == 'collected' else
                  '到期后才可入队，不保证立即拜访')
        result.append((row.account, row.name, state, when, observation_label(row),
                       local_time(row.observed_at) if row.observed_at else '—', reason))
    state_label = {'running': '搜索采集运行中', 'yielded': '搜索采集已让行',
                   'waiting': '搜索采集等待中', 'stopped': '搜索采集未运行'}.get(runtime.get('state'), '搜索采集未运行')
    detail = runtime.get('reason') or ''
    if active:
        detail += f'｜本轮当前及剩余 {len(actual)} 位（实际队列顺序）'
    else:
        detail += '｜尚无正在执行的本轮队列'
    if runtime.get('next_run_at') is not None:
        detail += '｜计划唤醒 ' + local_time(runtime['next_run_at']) + '（可能因种植/订单让行）'
    summary = f'{state_label}｜{detail.lstrip("｜")}\n下轮候选预览 {len(preview)} 位（优先 {sum(r.status == "priority" for r in preview)}）｜等待复访 {len(groups["waiting"])} 位｜采集结果待确认 {len(groups["pending"])} 位。候选不是执行承诺。'
    return result, summary
