import json
import random
import re
import threading
import time
from pathlib import Path

import requests

from .api import (
    GameRequestError,
    get_game_client,
    oid,
    query_bulletin,
    query_battle_detail,
    query_member_logs,
    query_guild,
    query_top_guilds,
    list_accounts,
    update_accounts,
    SELF_GUILD,
)
from .database import (
    ALIAS_PATH,
    DATA_DB_PATH,
    MASTER_DB_PATH,
    connect_data,
    existing_battle_ids,
    init_database,
    save_battle_rows,
    save_defence_match,
    save_player_equipment,
    today,
)
from .daily import run_daily_cleanup, run_pvp_rewards
from .master import update_master_db

WORKFLOW_LOCK = threading.Lock()

# User-confirmed season schedule: season 11 begins at week 662 (13 weeks each).
GVG_SEASON_WEEKS = 13
GVG_FIRST_SEASON_WEEK = 532


def gvg_collection_pause(data):
    """Wait for stable rankings through the first week's settlement (~1)."""
    server = (data.get('GuildWarData') or {}).get('ServerInfo') or {}
    try:
        start_week = int(server['StartWeek'])
        season = int(server['NowSeasonID'])
        match = re.fullmatch(r'(\d+)~([135])', str(server['NowGuildWarID']))
        if match is None or season < 1 or start_week != GVG_FIRST_SEASON_WEEK:
            raise ValueError
        week, day = map(int, match.groups())
        first_week = start_week + GVG_SEASON_WEEKS * (season - 1)
        if not first_week <= week < first_week + GVG_SEASON_WEEKS:
            raise ValueError
    except (KeyError, TypeError, ValueError):
        return '赛季信息缺失或与13周规则不符，暂缓前20公会战绩采集'
    if (week, day) < (first_week + 1, 3):
        return '第{}赛季初期，前20公会战绩采集从 {}~3 开始（当前 {}）'.format(
            season, first_week + 1, server['NowGuildWarID'])
    return None


def current_match_id(data):
    server = (data.get('GuildWarData') or {}).get('ServerInfo') or {}
    match_id = str(server.get('NowGuildWarID') or '')
    if not re.fullmatch(r'\d+~[135]', match_id):
        raise GameRequestError('团战响应缺少有效 NowGuildWarID')
    return match_id

# Borrowed from StardustChocolate/openrubi
ALIAS_URL = (
    'https://github.com/StardustChocolate/openrubi/raw/refs/heads/main/'
    'arkrecode/members/character_dic.json'
)


def collect_defences(data, account, match_id, db_path=DATA_DB_PATH):
    war = data.get('GuildWarData')
    if not isinstance(war, dict):
        raise GameRequestError('团战响应缺少有效 GuildWarData，无法判断开战状态')
    def guild(camp):
        info = (camp or {}).get('GuildInfo') or {}
        return {'id': oid(info.get('_id') or info.get('GuildID') or (camp or {}).get('GuildID')),
                'name': str(info.get('Name') or '')}
    my_camp = war.get('MyCampData') or {}
    our = guild(my_camp)
    if not our['name']:
        raise GameRequestError('团战响应缺少我方公会信息')
    camp = war.get('EnemyCampData') or {}
    enemy = guild(camp)
    players = camp.get('PlayerInfoList') or []
    if not isinstance(players, list):
        raise GameRequestError('敌方防守列表格式异常')
    members = []
    for player in players:
        info = player.get('PlayerInfo') or {}
        defence = player.get('DefenceTeamData')
        if info.get('CUID') is None or not isinstance(defence, dict):
            raise GameRequestError('敌方成员缺少 CUID 或防守数据')
        member = dict(cuid=int(info['CUID']), name=str(info.get('Name') or info['CUID']))
        members.append(member)
    if members and not enemy['name']:
        raise GameRequestError('敌方防守存在但缺少公会信息')
    route = (account, SELF_GUILD)
    if players:
        save_defence_match(route, match_id, our, enemy, players, db_path)
    else:
        own_players = my_camp.get('PlayerInfoList') or []
        if not isinstance(own_players, list):
            raise GameRequestError('我方防守列表格式异常')
        save_defence_match(route, match_id, our, enemy, [
            player for player in own_players
            if (player.get('PlayerInfo') or {}).get('CUID') is not None
            and isinstance(player.get('DefenceTeamData'), dict)
            and player['DefenceTeamData']
        ], db_path, own_camp=True)
    return our, enemy, members


def collect_equipment(client, members, db_path=DATA_DB_PATH):
    saved, failures = 0, []
    for member in members:
        try:
            card = client.call('AccountHandler.QueryPlayerCardData',
                               {'CUID': member['cuid']}, required_key='BattleSupportData')
            if not isinstance(card.get('PVPInfo'), dict):
                raise GameRequestError('玩家卡缺少竞技场防守数据')
            save_player_equipment(card, member['cuid'], db_path)
            saved += 1
        except Exception as exc:
            failures.append('装备采集 {}（{}）失败：{}'.format(
                member['name'], member['cuid'], exc))
    return saved, failures


def guild_members(guild_data):
    guild = guild_data.get('GuildData') or {}
    members = guild.get('MemberList')
    if members is None:
        members = guild.get('MemberInfoList')
    if members is None:
        members = guild_data.get('MemberList')
    if members is None:
        members = guild_data.get('MemberInfoList')
    if not isinstance(members, list):
        raise GameRequestError('公会响应缺少成员列表')
    return members


def partial_guild_info(data):
    guild = (data or {}).get('GuildData') or {}
    info = (guild.get('Info') or guild.get('GuildInfo')
            or guild.get('GuildSubInfo') or guild)
    return {
        'id': oid(info.get('_id') or guild.get('_id')),
        'name': str(info.get('Name') or guild.get('Name') or ''),
    }


def partial_enemy_guild_id(data):
    """Old partial-guild responses may nest the campaign at different levels."""
    if isinstance(data, dict):
        candidate = data.get('EnemyGuildID')
        if candidate:
            return oid(candidate)
        for value in data.values():
            guild_id = partial_enemy_guild_id(value)
            if guild_id:
                return guild_id
    elif isinstance(data, list):
        for value in data:
            guild_id = partial_enemy_guild_id(value)
            if guild_id:
                return guild_id
    return ''


def _roster_roles(member):
    """Partial guild responses expose role IDs, not reliable equipment or stats."""
    defence = member.get('DefenceTeamData')
    if not isinstance(defence, dict):
        return []
    roles = []
    for team, key in enumerate(('FirstTeam', 'SecondTeam'), 1):
        side = defence.get(key)
        positions = side.get('PositionRoleMap') if isinstance(side, dict) else None
        if not isinstance(positions, dict) or len(positions) > 3:
            continue
        for pos, role in positions.items():
            role_id = role.get('StaticID') if isinstance(role, dict) else None
            if role_id and str(pos).isdecimal() and str(role_id).strip():
                roles.append((team, int(pos), str(role_id).strip()))
    return roles


def collect_target_members(client, target_id, match_id, db_path=DATA_DB_PATH):
    route = (client.account, target_id)
    target_data = query_guild(client, target_id)
    target = partial_guild_info(target_data)
    if not target['name']:
        raise GameRequestError('目标公会响应缺少公会名')
    target['id'] = target['id'] or target_id
    enemy_id = partial_enemy_guild_id(target_data)
    if not enemy_id:
        save_defence_match(route, match_id, target, {}, [], db_path)
        return {'target': target['name'], 'enemy': None,
                'members': 0, 'lineups': 0, 'match_id': None}
    # A roster-only account must never fetch its own private defence.
    if not match_id:
        match_id = today()
    enemy_data = query_guild(client, enemy_id)
    enemy = partial_guild_info(enemy_data)
    if not enemy['name']:
        raise GameRequestError('对手公会响应缺少公会名')
    enemy['id'] = enemy['id'] or enemy_id
    members = []
    for item in guild_members(enemy_data):
        player = item.get('PlayerInfo') or item
        cuid = player.get('CUID')
        if cuid is None:
            raise GameRequestError('对手公会成员缺少 CUID')
        members.append({'PlayerInfo': player, 'DefenceRoles': _roster_roles(item)})
    if not members:
        raise GameRequestError('对手公会没有成员数据')
    save_defence_match(route, match_id, target, enemy, members, db_path)
    return {'target': target['name'], 'enemy': enemy['name'],
            'members': len(members), 'match_id': match_id,
            'lineups': sum(len(m['DefenceRoles']) == 6 for m in members)}


def collect_gvg_battle_refs(client, guild_data_list):
    refs = {}
    failed_members = 0
    seen_cuids = set()
    for guild_data in guild_data_list:
        for member in guild_members(guild_data):
            player = member.get('PlayerInfo') or {}
            cuid = player.get('CUID')
            if cuid is None or int(cuid) in seen_cuids:
                continue
            seen_cuids.add(int(cuid))
            try:
                logs = query_member_logs(client, cuid)
            except Exception:
                failed_members += 1
                continue
            for item in logs.get('SubLogs') or []:
                battle_id = oid(item.get('_id'))
                if battle_id:
                    refs[battle_id] = item
    return refs, failed_members


def _parsed_unit(pos, role, dead_ids):
    object_id = oid((role or {}).get('_id'))
    return {
        'pos': int(pos),
        'role_id': str((role or {}).get('StaticID') or ''),
        'star': int((role or {}).get('Star') or 0),
        'awaken': int((role or {}).get('AwakenLV') or 0),
        'imprint': int((role or {}).get('ImprintLV') or 0),
        'dead': object_id in dead_ids,
    }


def parse_battle_detail(data):
    logs = data.get('Logs') or []
    if not logs:
        raise GameRequestError('战斗详情缺少 Logs')
    log = logs[0]
    battle_id = oid(log.get('_id'))
    start_ts = int(((log.get('StartTime') or {}).get('$date')) or 0)
    attacker = log.get('AttackerPlayerInfo') or {}
    defender = log.get('DefenderPlayerInfo') or {}
    atk_guild = (attacker.get('GuildSubInfo') or {}).get('Name', '')
    def_guild = (defender.get('GuildSubInfo') or {}).get('Name', '')
    rows = []
    for round_idx, item in enumerate(log.get('EndDatas') or [], 1):
        battle_info = item.get('StartBattleInfo') or {}
        camp1 = ((battle_info.get('CampData1') or {}).get(
            'PositionRoleMap') or {})
        camp2 = ((battle_info.get('CampData2') or {}).get(
            'PositionRoleMap') or {})
        dead_ids = {oid(value) for value in item.get('Camp1DeadList') or []}
        dead_ids.update(oid(value) for value in item.get('Camp2DeadList') or [])
        atk_team = sorted(
            (_parsed_unit(pos, role, dead_ids) for pos, role in camp1.items()),
            key=lambda unit: unit['pos'],
        )
        def_team = sorted(
            (_parsed_unit(pos, role, dead_ids) for pos, role in camp2.items()),
            key=lambda unit: unit['pos'],
        )
        if len(atk_team) != 3 or len(def_team) != 3:
            continue
        rows.append({
            'battle_id': battle_id,
            'round_idx': round_idx,
            'start_ts': start_ts,
            'atk_cuid': int(attacker.get('CUID') or 0),
            'atk_name': str(attacker.get('Name') or ''),
            'atk_guild': str(atk_guild),
            'def_cuid': int(defender.get('CUID') or 0),
            'def_name': str(defender.get('Name') or ''),
            'def_guild': str(def_guild),
            'win': item.get('Result') == 'Win',
            'atk_team': atk_team,
            'def_team': def_team,
        })
    if not battle_id or not rows:
        raise GameRequestError('战斗详情没有可入库的回合')
    return rows


def update_gvg_battles(client, guild_data_list, db_path=DATA_DB_PATH):
    refs, member_failures = collect_gvg_battle_refs(
        client, guild_data_list)
    init_database(db_path)
    conn = connect_data(db_path)
    saved = 0
    detail_failures = 0
    parse_failures = 0
    consecutive_failures = 0
    try:
        known_ids = existing_battle_ids(refs, db_path, conn)
        for battle_id in sorted(set(refs) - known_ids):
            try:
                detail = query_battle_detail(client, battle_id)
            except Exception:
                detail_failures += 1
                consecutive_failures += 1
                if consecutive_failures >= 3:
                    client.login(attempts=3, force=True)
                    consecutive_failures = 0
                continue
            consecutive_failures = 0
            try:
                rows = parse_battle_detail(detail)
            except Exception:
                parse_failures += 1
                continue
            if save_battle_rows(rows, db_path, conn):
                saved += 1
    finally:
        conn.close()
    return {
        'saved': saved,
        'member_failures': member_failures,
        'detail_failures': detail_failures,
        'parse_failures': parse_failures,
    }


def update_aliases(path=ALIAS_PATH, session=None):
    http = session or requests.Session()
    response = http.get(ALIAS_URL, timeout=60)
    response.raise_for_status()
    aliases = response.json()
    if not isinstance(aliases, dict):
        raise RuntimeError('角色别名表不是 JSON 对象')
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + '.tmp')
    with temp_path.open('w', encoding='utf-8') as file:
        json.dump(aliases, file, ensure_ascii=False, indent=2)
    temp_path.replace(path)
    return len(aliases)


def update_master(bulletin, http):
    _, changed = update_master_db(bulletin, MASTER_DB_PATH, session=http)
    return changed


def update_all_sync(run_daily=False, report_first=None):
    if not WORKFLOW_LOCK.acquire(blocking=False):
        raise GameRequestError('已有日常或数据采集任务运行中')
    try:
        return _update_all_sync(run_daily, report_first)
    finally:
        WORKFLOW_LOCK.release()


def cleanup_account(client):
    """Return one status while keeping daily failures local to the account."""
    try:
        report = run_daily_cleanup(client, client.login_data)
        return '；'.join(report['warnings']) or '正常'
    except Exception as exc:
        return '失败：{}'.format(exc)


def _query_war(client, logged_in, report_first=None):
    # Temporary cross-reset session check for the scheduled job only.
    started = time.time()
    reset = int(started // 86400) * 86400

    def first_result(result, error):
        session = '跨日旧会话' if logged_in < reset else '登录完成时已过整点，未测到旧会话'
        stamp = time.strftime('%H:%M:%S', time.gmtime(started + 8 * 3600))
        if error is not None:
            status = '失败（{}：{}），不能仅凭失败判定强制下线'.format(
                type(error).__name__, str(error)[:150])
        elif not isinstance(result.get('GuildWarData'), dict) or not result['GuildWarData']:
            status = '响应缺少有效团战数据，无法判断'
        else:
            status = '成功'
        report_first('{} {} 团战首次查询{}（{}）'.format(stamp, client.account, status, session))

    return client.call('GuildWarHandler.QueryFullGuildWarData', {},
                       required_key='GuildWarData',
                       on_first_result=first_result if report_first else None)


def _refresh_resources(warnings):
    master_changed = False
    alias_count = 0
    with requests.Session() as download_session:
        try:
            bulletin = query_bulletin(download_session)
            master_changed = update_master(
                bulletin, download_session)
        except Exception as exc:
            warnings.append('master.db 更新失败：{}'.format(exc))
        try:
            alias_count = update_aliases(session=download_session)
        except Exception as exc:
            warnings.append('角色别名表下载失败：{}'.format(exc))

    warnings.append('别名 {} 条，master.db {}'.format(
        alias_count, '已更新' if master_changed else '未更新'))


def _collect_own_war(client, war, match_id, lines):
    ours, enemy, members = collect_defences(war, client.account, match_id)
    if not members:
        lines.append(f"{ours['name']} 暂无对手")
        return
    saved, failures = collect_equipment(client, members)
    lines.append("{} vs {}，装备采集 {}/{} 人".format(
        ours['name'], enemy['name'], saved, len(members)))
    lines.extend(failures)


def _collect_battles(client, war, lines):
    pause = gvg_collection_pause(war)
    if pause:
        lines.append(pause)
        return
    guilds = query_top_guilds(client)
    result = update_gvg_battles(client, guilds)
    lines.append("前排团 {} 个，团战战斗新增 {} 场".format(len(guilds), result['saved']))
    for key, label in (('member_failures', '成员日志'), ('detail_failures', '战斗详情'),
                       ('parse_failures', '战斗解析')):
        if result[key]:
            lines.append('{}失败 {} 条'.format(label, result[key]))


def _update_all_sync(run_daily=False, report_first=None):
    init_database()
    reports = {}
    shared = []
    accounts, pool = update_accounts()
    collectors = []
    season_data = None
    resources_ready = False
    match_id = None
    for cuid in accounts:
        lines = reports[cuid] = []
        try:
            client = get_game_client(reload_config=True, account=cuid)
            client.login(attempts=3, force=True)
        except Exception as exc:
            lines.append(f'登录失败：{exc}')
            continue

        logged_in = time.time()
        if client.account != cuid:
            reports[client.account] = reports.pop(cuid)
            lines.append(f'已将配置 CUID 从 {cuid} 更新为 {client.account}')
        if cuid in pool:
            collectors.append((client, logged_in))
        if run_daily:
            remaining = 86400 - logged_in % 86400
            if remaining <= 10:
                time.sleep(remaining)
        targets = dict.fromkeys(client.config.get('GroupIDs', {}).values())
        war = None
        if SELF_GUILD in targets:
            try:
                war = _query_war(client, logged_in, report_first if run_daily else None)
                if not isinstance(war.get('GuildWarData'), dict):
                    war = None
                    raise GameRequestError('团战响应缺少有效 GuildWarData')
            except Exception as exc:
                lines.append(f'团战查询失败：{exc}')
            report_first = None
            if war:
                if war['GuildWarData'].get('ServerInfo'):
                    season_data = war
                try:
                    match_id = current_match_id(war)
                except GameRequestError:
                    match_id = None
        if not resources_ready:
            _refresh_resources(shared)
            resources_ready = True

        for target in targets:
            try:
                if target == SELF_GUILD:
                    if war is not None:
                        _collect_own_war(client, war, match_id, lines)
                else:
                    result = collect_target_members(
                        client, target, match_id)
                    lines.append('{} vs {}，名单 {} 人，返回完整六人阵容 {} 人'.format(
                        result['target'], result['enemy'] or '暂无对手',
                        result['members'], result['lineups']))
            except Exception as exc:
                lines.append(f'{target} 采集失败：{exc}')

        if run_daily:
            lines.append('日常：' + cleanup_account(client))
        if not lines:
            lines.append('未配置群，跳过群数据采集')
    if collectors:
        collector, login_time = random.choice(collectors)
        shared.append(f'前20采集账号：{collector.account}')
        try:
            # Season timing is server-wide. Only fetch it separately if no self query supplied it.
            if season_data is None:
                season_data = _query_war(collector, login_time)
            _collect_battles(collector, season_data, shared)
        except Exception as exc:
            shared.append(f'前20采集失败：{exc}')
    elif pool:
        shared.append('前20采集跳过：候选账号均未登录成功')
    return {'accounts': reports, 'shared': shared}


def run_daily_sync():
    if not WORKFLOW_LOCK.acquire(blocking=False):
        raise GameRequestError('已有日常或数据采集任务运行中')
    try:
        summaries = []
        for account in list_accounts():
            try:
                client = get_game_client(reload_config=True, account=account)
                client.login(attempts=3, force=True)
                account = client.account
                status = cleanup_account(client)
            except Exception as exc:
                status = '失败：{}'.format(exc)
            summaries.append('{}日常：{}'.format(account, status))
        return {'summary': '\n'.join(summaries)}
    finally:
        WORKFLOW_LOCK.release()


def run_pvp_rewards_sync():
    if not WORKFLOW_LOCK.acquire(blocking=False):
        return [], []
    try:
        return run_pvp_rewards()
    finally:
        WORKFLOW_LOCK.release()


def daily_result_text(result):
    return '日常清理完成\n' + result['summary']


def update_result_text(result):
    lines = ['团战任务结束']
    for name, statuses in result['accounts'].items():
        lines.append('{}：{}'.format(name, '；'.join(statuses)))
    return '\n'.join(lines + result['shared'])
