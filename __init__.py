from hoshino import Service, priv
from hoshino.typing import CQEvent
from .HoshinoBot.speed import (
    compute_speed_async,
    overtake_prob,
    parse_speed_input,
    parse_summary_input,
)

sv_name = '团战测速'
sv_help = (
    '[团战测速] 星陨计划团战测速，示例：\n'
    '团战测速\n'
    '水马 1 56 135\n'
    '水琴 1 70 170\n'
    '水拳 4 58 131\n'
    '朱茵 1 101\n'
    '盖儿 1 84\n'
    '（没输入速度的为敌方，101表示到达终点）\n'
    '[团战总结] 直接输出团战总结，示例：\n'
    '团战总结 上路上半 水马 1 56 135 水琴 1 70 170 水拳 4 58 131 朱茵 1 101 专武1.3w 盖儿 1 84 闪避羁绊\n'
    '[乱速] 计算两个角色乱速的概率，示例：\n'
    '乱速 245 240\n'
).strip()

sv = Service(name=sv_name, use_priv=priv.NORMAL, manage_priv=priv.ADMIN,
             visible=True, enable_on_default=True, bundle='娱乐', help_=sv_help)

# 示例：团战测速 水马 1 56 135 水琴 1 70 170 水拳 4 58 131 朱茵 1 101 盖儿 1 84
@sv.on_prefix('团战测速')
async def speed_test(bot, ev: CQEvent):
    # Extract plain text after 团战测速
    raw = ev.message.extract_plain_text()
    # Output instructions if no text is provided
    if not raw.strip():
        await bot.finish(ev, sv_help, at_sender=False)
    # Parse the input tokens
    try:
        allies, enemies = parse_speed_input(raw)
        if not allies or not enemies:
            raise ValueError
        # Compute the speeds of enemies
        ret = await compute_speed_async(allies=allies, enemies=enemies,
                                        N_sample=int(1e6))
    except Exception:
        await bot.finish(ev,
            '输入错误，请检查输入，或发团战测速查看详细用法', at_sender=False)
    lines = []
    for (enemy, enemy_min, enemy_max, mean, med, mode_int, ally_min) in ret:
        enemy = enemy[0]
        lines.append(
            f'- {enemy}：速度区间[{enemy_min:.1f}, {enemy_max:.1f}]，'
            f'MC均值{mean:.1f}，中位数{med:.1f}，最可能速度{mode_int:.0f}，'
            f'稳定超车速度{ally_min:.1f}'
        )
    msg = '\n'.join(lines)
    await bot.send(ev, msg, at_sender=False)

# 示例：团战总结 上路上半 水马 1 56 135 水琴 1 70 170 水拳 4 58 131 朱茵 1 101 专武1.3w 盖儿 1 84 闪避羁绊
@sv.on_prefix('团战总结')
async def speed_summary(bot, ev: CQEvent):
    raw = ev.message.extract_plain_text()
    if not raw.strip():
        await bot.finish(ev, sv_help, at_sender=False)
    try:
        title, allies, enemies = parse_summary_input(raw)
        if not allies or not enemies:
            raise ValueError
        ret = await compute_speed_async(allies=allies, enemies=enemies,
                                        N_sample=int(1e6))
    except Exception:
        await bot.finish(ev,
            '输入错误，请检查输入，或发团战测速查看详细用法', at_sender=False)
    # Sort by mode_int (most possible speed)
    ret = sorted(ret, key=lambda x: x[5], reverse=True)
    lines = []
    for (enemy, enemy_min, enemy_max, mean, med, mode_int, ally_min) in ret:
        enemy_name, note = enemy[0], enemy[3]
        lines.append(f"{enemy_name}{mode_int:.0f}{'-' + note if note else ''}")
    prefix = f"{title}：" if title else ""
    msg = prefix + "，".join(lines)
    await bot.send(ev, msg, at_sender=False)

@sv.on_rex(r'^乱速\s*(\d+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)$')
async def overtake(bot, ev: CQEvent):
    # Match input numbers
    match = ev['match']
    v1, v2 = sorted((float(match.group(1)), float(match.group(2))))
    try:
        # Calculate the overtaking probability
        prob = overtake_prob(v1, v2)
        percent = round(prob * 100, 2)
        await bot.send(ev,
            f'乱速的概率为：{percent}%', at_sender=False)
    except Exception:
        await bot.send(ev, '计算错误，请检查输入数值是否正确', at_sender=False)
