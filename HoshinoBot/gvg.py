import asyncio
import random
import re

from apscheduler.triggers.cron import CronTrigger

from .api import SELF_GUILD, group_accounts
from .database import init_database
from .queries import (
    format_defence,
    format_guild_history,
    format_member_history,
    format_member_player,
    format_member_solutions,
    format_solutions,
    format_wrongbook,
    resolve_member_info_target,
    resolve_roles,
    set_max_speed,
    set_member_info,
)
from .updater import (
    daily_result_text,
    run_daily_sync,
    run_pvp_rewards_sync,
    update_all_sync,
    update_result_text,
)


async def report_to_superuser(message):
    import hoshino
    from hoshino.config import SUPERUSERS

    if not SUPERUSERS:
        return False
    bot = hoshino.get_bot()
    self_ids = list(bot.get_self_ids())
    if not self_ids:
        return False
    await bot.send_private_msg(
        self_id=random.choice(self_ids),
        user_id=SUPERUSERS[0],
        message=message,
    )
    return True


async def run_update_job(service, bot=None, ev=None, notify_superuser=True,
                         run_daily=False):
    loop = asyncio.get_running_loop()

    async def send_first_result(message):
        try:
            if not await report_to_superuser(message):
                service.logger.warning('团战首查结果未能私信：{}'.format(message))
        except Exception:
            service.logger.exception('团战首查结果 QQ 私信发送失败')

    def report_first(message):
        asyncio.run_coroutine_threadsafe(send_first_result(message), loop)

    try:
        result = await asyncio.to_thread(
            update_all_sync, run_daily=run_daily,
            report_first=report_first if run_daily else None)
        message = update_result_text(result)
        status = '团战更新结束'
    except Exception as exc:
        service.logger.exception(exc)
        message = '团战数据更新失败：\n{}'.format(exc)
        status = '团战更新失败'
    sent = False
    if notify_superuser:
        try:
            sent = await report_to_superuser(message)
        except Exception:
            service.logger.exception('团战更新结果私信失败')
    if not sent or bot is None:
        service.logger.info(message)
    if bot is not None and ev is not None:
        # The combined report may contain private details from other groups.
        detail = '详情已私信 Bot 主' if sent else '详情请查看 Bot 日志'
        await bot.send(ev, f'{status}，{detail}。', at_sender=False)


async def run_daily_job(service, bot=None, ev=None, notify_superuser=True):
    try:
        result = await asyncio.to_thread(run_daily_sync)
        message = daily_result_text(result)
    except Exception as exc:
        service.logger.exception(exc)
        message = '日常清理失败：{}'.format(exc)
    if bot is not None and ev is not None:
        await bot.send(ev, message, at_sender=False)
    else:
        service.logger.info(message)
    if notify_superuser:
        await report_to_superuser(message)


GVG_HELP_SELF = (
    '团战指令：\n'
    '团战 [作业] 角色1 角色2 角色3\n'
    '团战 [数据] 玩家名或UID\n'
    '团战 错题本 团名 [场数]\n'
    '团战 清日常（仅限Bot主）\n'
    '团战 更新数据（仅限Bot主）'
)
GVG_HELP_GUILD = (
    '团战指令：\n'
    '团战 [作业] 角色1 角色2 角色3\n'
    '团战 一速 玩家名或UID 速度\n'
    '团战 信息 玩家名或UID 内容\n'
    '团战 历史（当前对手情报汇总）\n'
    '团战 历史 玩家名或UID\n'
    '团战 玩家名或UID\n'
    '团战 错题本 团名 [场数]\n'
    '团战 清日常（仅限Bot主）\n'
    '团战 更新数据（仅限Bot主）'
)

# Serialize queries, including snapshot reads, to bound concurrent memory.
QUERY_LOCK = asyncio.Lock()


def query_reply(raw, routes, has_images=False):
    if len(routes) > 1:
        for route in routes:
            prefix = f'[{route[0]}]'
            if raw.startswith(prefix):
                routes = [route]
                raw = raw[len(prefix):].strip()
                break
    selves = [r for r in routes if r[1] == SELF_GUILD]
    targets = {r[1]: r for r in routes if r[1] != SELF_GUILD}
    if not raw:
        help_text = []
        if selves:
            help_text.append(GVG_HELP_SELF)
        if targets:
            help_text.append(GVG_HELP_GUILD)
        if len(routes) > 1:
            help_text.append('可指定账号，例如“团战 [{}] 玩家名”。可选账号：{}'.format(
                routes[0][0], '、'.join(name for name, _ in routes)))
        return '\n'.join(help_text)
    if raw == '错题本' or re.match(r'错题本\s', raw):
        content = raw[len('错题本'):].strip()
        match = re.fullmatch(r'(.+?)(?:\s+(\d+))?', content)
        if not match:
            return '格式：团战 错题本 团名 [场数]'
        return format_wrongbook(match.group(1), match.group(2) or 1)
    if raw in ('防守', '胜率表') or re.match(r'(防守|胜率表)\s', raw):
        return '该指令暂不支持。'
    member_command = raw.split()[0] in ('一速', '历史', '信息')
    if member_command and not targets:
        return '本群未绑定目标公会，不支持“{}”指令。'.format(raw.split()[0])
    own = bool(selves) and not member_command
    if not own:
        if len(targets) > 1:
            return '请指定目标公会对应的账号，例如“团战 [{}] {}”。可选账号：{}'.format(
                next(iter(targets.values()))[0], raw, '、'.join(name for name, _ in targets.values()))
        route = next(iter(targets.values()))
    if not own and (raw == '一速' or re.match(r'一速\s', raw)):
        content = raw[len('一速'):].strip()
        match = re.fullmatch(r'(.+?)\s+(\d{1,4}(?:-\d{1,4}|\+)?)', content)
        if not match:
            return '格式：团战 一速 玩家名或UID 227（或265-270、122+）'
        return set_max_speed(match.group(1), match.group(2), route)
    if not own and (raw == '历史' or re.match(r'历史\s', raw)):
        query = raw[len('历史'):].strip()
        return format_member_history(query, route) if query else format_guild_history(route)
    if not own and (raw == '信息' or re.match(r'信息\s', raw)):
        if has_images:
            return '当前版本的团战信息只支持文字。'
        body = raw[len('信息'):].strip()
        player, payload_start, error = resolve_member_info_target(body, route)
        return error or set_member_info(player, body[payload_start:], route)
    if own and (raw == '数据' or re.match(r'数据\s', raw)):
        query = raw[2:].strip()
        return format_defence(query, *selves) if query else '格式：团战 数据 玩家名或UID'
    if not own and (raw == '数据' or re.match(r'数据\s', raw)):
        return '本群请用“团战 玩家名或UID”查询手动信息。'
    explicit = raw.startswith('作业')
    parts = (raw[2:].strip() if explicit else raw).split()
    if explicit or len(parts) == 3:
        if len(parts) != 3:
            return '格式：团战 [作业] 角色1 角色2 角色3'
        role_ids, error = resolve_roles(parts)
        if not error:
            return (format_member_solutions(role_ids, route) if not own
                    else format_solutions(role_ids))
        if explicit:
            return error
        # A player's full name may contain spaces.
    return format_member_player(raw, route) if not own else format_defence(raw, *selves)


_REGISTERED = False


def register_gvg(service):
    global _REGISTERED
    if _REGISTERED:
        return
    _REGISTERED = True
    init_database()

    @service.scheduled_job(
        CronTrigger(hour=23, minute=59, second=50, timezone='UTC'),
        misfire_grace_time=30)
    async def gvg_daily_update():
        await run_update_job(service, run_daily=True)

    @service.scheduled_job(
        CronTrigger(day_of_week='sun', hour='22', minute='4-59/8',
                           second=0, timezone='UTC'),
        max_instances=1, coalesce=True)
    @service.scheduled_job(
        CronTrigger(day_of_week='sun', hour='21,23', minute='0-59/8',
                           second=0, timezone='UTC'),
        max_instances=1, coalesce=True)
    async def pvp_week_reward():
        try:
            messages, entry_reports = await asyncio.to_thread(run_pvp_rewards_sync)
            for message in messages:
                service.logger.info('PVP weekly reward: {}'.format(message))
        except Exception as exc:
            service.logger.exception(exc)
            entry_reports = ['JJC 定时进场任务异常，进场结果未确认，请查看机器人日志。']
        if entry_reports:
            message = '\n'.join(entry_reports)
            service.logger.info(message)
            try:
                if not await report_to_superuser(message):
                    service.logger.warning('JJC 进场结果未能私信，无可用 QQ 或 Bot 主配置')
            except Exception:
                service.logger.exception('JJC 进场结果 QQ 私信发送失败')

    @service.on_prefix('团战')
    async def gvg_command(bot, ev):
        raw = ev.message.extract_plain_text().strip()
        if raw.startswith(('测速', '总结')):
            return
        try:
            routes = group_accounts(getattr(ev, 'group_id', None),
                                    include_pending=raw in ('更新数据', '清日常'))
        except Exception as exc:
            service.logger.exception(exc)
            await bot.send(ev, '团战群配置错误：{}'.format(exc), at_sender=False)
            return
        if not routes:
            return

        if raw == '更新数据':
            from hoshino.config import SUPERUSERS
            if str(ev.user_id) not in {str(user) for user in SUPERUSERS}:
                await bot.send(ev, '只有机器人主人可以强制更新数据。',
                               at_sender=False)
                return
            await bot.send(ev, '开始更新团战数据，请稍候。', at_sender=False)
            await run_update_job(
                service, bot=bot, ev=ev, notify_superuser=True)
            return

        if raw == '清日常':
            from hoshino.config import SUPERUSERS
            if str(ev.user_id) not in {str(user) for user in SUPERUSERS}:
                await bot.send(ev, '只有机器人主人可以清理日常。',
                               at_sender=False)
                return
            await bot.send(ev, '开始清理日常，请稍候。', at_sender=False)
            await run_daily_job(
                service, bot=bot, ev=ev, notify_superuser=False)
            return

        try:
            async with QUERY_LOCK:
                has_images = any(
                    (segment.get('type') if hasattr(segment, 'get')
                     else getattr(segment, 'type', None)) == 'image'
                    for segment in ev.message)
                message = await asyncio.to_thread(
                    query_reply, raw, routes, has_images)
        except Exception as exc:
            service.logger.exception(exc)
            message = '查询失败：{}'.format(exc)
        await bot.send(ev, str(message).lstrip('\r\n'), at_sender=False)
