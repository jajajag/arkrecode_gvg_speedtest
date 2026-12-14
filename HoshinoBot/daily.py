import copy
import math
import random
import re
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .api import GameRequestError, get_game_client, list_accounts, oid
from .database import MASTER_DB_PATH, now_ms


PVP_RETRY_INTERVAL = timedelta(minutes=8)
HUNT_STATUS_ID = 'HuntActivity'
HUNT_ELEMENTS = ('Fire', 'Ice', 'Earth', 'Light', 'Dark')
HUNT_NAMES = dict(zip(HUNT_ELEMENTS, ('火', '水', '木', '光', '暗')))
HUNT_ESSENCE_IDS = {
    'Fire': 'CR15', 'Ice': 'CR35', 'Earth': 'CR25',
    'Light': 'CR55', 'Dark': 'CR45',
}
DAILY_FREE_SUMMON_ID = 'NormalSummon'
QUEST_BATCH_SIZE = 10
SUPPORT_ITEM_IDS = ('CR14', 'CR24', 'CR34', 'CR44', 'CR54')
LAB_REWARD_ROUTES = (
    ('ArkStarForceLabHandler.ChargeTesseract', 'NextCanChargeTime'),
    ('ArkStarForceLabHandler.RewardPotion', 'NextCanReceivePotionTime'),
    ('ArkStarForceLabHandler.RewardStarForce',
     'NextCanReceiveStarForceTime'),
    ('ArkStarForceLabHandler.RewardTesseract',
     'NextCanReceiveTesseractTime'),
)
DAILY_STORE_PURCHASES = (
    ({'StaticID': 'FriendShip3'}, 1),
    ({'StaticID': 'FriendShip4'}, 1),
    ({'StaticID': 'FriendShip6'}, 1),
    ({'StaticID': 'FriendShip7'}, 1),
    ({'StaticID': 'VIPGIFT_VIPQuick1'}, 1),
    ({'StaticID': 'VIPGIFT_VIPQuick2'}, 1),
    ({'StaticID': 'VIPGIFT_VIPQuick3'}, 1),
    ({'StaticID': 'VIPGIFT_VIPQuick4'}, 1),
    ({'StaticID': 'MedalHonor2'}, 3),
)
SCORE_REWARD_IDS = (
    ('DailyScore', (10, 20, 30, 50, 80, 100)),
    ('WeekScore', (20, 40, 60, 80, 100, 120)),
    ('FantasyStar', tuple(range(1, 11))),
)
BRANCH_REWARD_COUNT = 6
BRANCH_ACHIEVEMENT_COUNT = 8
SECRET_SHOP_ITEMS = {
    'EC11', 'EC21', 'EC31', 'EC41', 'EC51', 'EC61',
    '5', '6',
}
RAINBOW_SHOP_COMMODITY = 'RainbowStarSourceBox10'
SHOP_EQUIPMENT_PREFIXES = {'E010', 'E016', 'E022', 'E028', 'E034'}
SHOP_EQUIPMENT_PARTS = {
    '1': 'Weapon', '2': 'Head', '3': 'Body',
    '4': 'Necklace', '5': 'Ring', '6': 'Shoes',
}


def walk(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk(child)


def get_nested(value, *keys):
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def date_ms(value):
    try:
        if isinstance(value, dict):
            value = value.get('$date')
        return int(value)
    except (TypeError, ValueError):
        return 0


def same_server_day(left_ms, right_ms=None):
    """Return whether two timestamps fall in the same UTC server day.

    The game resets daily state at 00:00 UTC (08:00 in China), so converting
    timestamps to China time before comparing dates would reset eight hours
    too early.
    """
    if not left_ms:
        return False
    right_ms = now_ms() if right_ms is None else int(right_ms)
    left_day = datetime.fromtimestamp(left_ms / 1000, timezone.utc).date()
    right_day = datetime.fromtimestamp(right_ms / 1000, timezone.utc).date()
    return left_day == right_day


def intv(value, default=0):
    try:
        return default if value in (None, '') else int(value)
    except (TypeError, ValueError):
        return default


class DailyReport:
    def __init__(self):
        self.warnings = []

    def warn(self, message):
        if message not in self.warnings and len(self.warnings) < 8:
            self.warnings.append(message)

    def fail(self, section, exc):
        self.warn('{}：{}'.format(section, exc))


def safe_call(client, report, section, route, data=None,
              skip_if=False, delay=(0.15, 0.35),
              report_failure=False):
    if skip_if:
        return None
    try:
        return client.call_once(route, data or {}, delay=delay)
    except Exception as exc:
        if report_failure:
            report.fail(section, exc)
        return None


def table_columns(db_path, table):
    db_path = Path(db_path)
    if not db_path.is_file():
        return set()
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            return {
                str(row[1])
                for row in conn.execute(
                    'PRAGMA table_info("{}")'.format(
                        table.replace('"', '""')))
            }
        finally:
            conn.close()
    except sqlite3.Error:
        return set()


def load_equipment_parts(db_path=MASTER_DB_PATH):
    if 'Part' not in table_columns(db_path, 'Equipment'):
        return {}
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            return {
                str(row[0]): str(row[1])
                for row in conn.execute('SELECT ID, Part FROM Equipment')
            }
        finally:
            conn.close()
    except sqlite3.Error:
        return {}


def role_score(role):
    score = len(role)
    for key in (
            'StaticID', 'LV', 'AwakenLV', 'Star', 'Skills',
            'EquipmentMap', 'ArtifactData'):
        if key in role:
            score += 1
    return score


class LoginTeamBuilder:
    def __init__(self, login_data):
        self.login_data = login_data
        self.equipment_parts = load_equipment_parts()
        self.roles = self.collect_roles()
        self.equips, self.artifacts = self.collect_gear()

    def collect_roles(self):
        roles = {}
        for node in walk(self.login_data):
            role_id = oid(node.get('_id'))
            static_id = node.get('StaticID')
            if not role_id or not isinstance(static_id, str):
                continue
            if not static_id.startswith('H'):
                continue
            if 'Skills' not in node and 'LV' not in node \
                    and 'AwakenLV' not in node:
                continue
            old = roles.get(role_id)
            if old is None or role_score(node) > role_score(old):
                roles[role_id] = copy.deepcopy(node)
        return roles

    def collect_gear(self):
        equips = {}
        artifacts = {}
        for node in walk(self.login_data):
            role_id = oid(node.get('EquipRole'))
            static_id = node.get('StaticID')
            if not role_id or not isinstance(static_id, str):
                continue
            if 'MainProp' in node or 'SubProps' in node or 'Set' in node:
                part = node.get('Part') or self.equipment_parts.get(static_id)
                if part:
                    equips.setdefault(role_id, {})[part] = copy.deepcopy(node)
            elif 'Enhance' in node:
                artifacts[role_id] = copy.deepcopy(node)
        return equips, artifacts

    def role_for_team(self, role_id):
        role = copy.deepcopy(self.roles.get(role_id) or {})
        if not role:
            raise GameRequestError('登录数据里找不到队伍角色：{}'.format(role_id))
        role['_id'] = role_id
        if role_id in self.equips:
            role.setdefault('EquipmentMap', {}).update(self.equips[role_id])
        if role_id in self.artifacts:
            role.setdefault('ArtifactData', self.artifacts[role_id])
        return role

    def build_camp(self, setting):
        role_pos_map = get_nested(setting, 'TeamSetting', 'RolePosMap') or {}
        if not role_pos_map:
            return None
        pos_map = {}
        for raw_role_id, raw_pos in role_pos_map.items():
            pos_map[str(raw_pos)] = self.role_for_team(oid(raw_role_id))
        camp = {'PositionRoleMap': pos_map}
        if setting.get('Name'):
            camp['Name'] = setting.get('Name')
        return camp

    def first_team(self):
        # Only the first usable team is needed; a broken later preset must not
        # abort the whole daily run.
        settings = get_nested(self.login_data, 'Teams', 'Settings') or []
        for setting in settings:
            try:
                camp = self.build_camp(setting)
            except GameRequestError:
                continue
            if camp and camp.get('PositionRoleMap'):
                return camp
        return None


def first_team(login_data):
    return LoginTeamBuilder(login_data).first_team()


def scene_is_passed(scene):
    return any(scene.get('Stars') or []) or intv(scene.get('PassCount')) > 0


def highest_passed_scene(login_data, pattern):
    best = (0, None)
    scenes = get_nested(login_data, 'SceneDataContainer', 'Scenes') or []
    for scene in scenes:
        static_id = scene.get('StaticID')
        if not isinstance(static_id, str) or not scene_is_passed(scene):
            continue
        match = re.fullmatch(pattern, static_id)
        if not match:
            continue
        index = intv(match.group(1))
        if index > best[0]:
            best = (index, static_id)
    return best


def has_active_status(login_data, static_id):
    login_time = date_ms(
        get_nested(login_data, 'Info', 'LoginTime')) or now_ms()
    statuses = get_nested(login_data, 'StatusContainer', 'List') or []
    for status in statuses:
        if status.get('StaticID') != static_id:
            continue
        start = date_ms(status.get('TriggerTime'))
        end = date_ms(status.get('EndTime'))
        if (not start or start <= login_time) and (not end or login_time < end):
            return True
    return False


def hunt_essence_counts(login_data):
    items = {
        item.get('StaticID'): intv(item.get('Count'))
        for item in get_nested(login_data, 'ItemContainer', 'Items') or []
    }
    return {element: items.get(static_id, 0)
            for element, static_id in HUNT_ESSENCE_IDS.items()}


def update_hunt_essence_counts(counts, result):
    """Prefer reported inventory totals; otherwise add the received drops."""
    item_elements = {sid: element for element, sid in HUNT_ESSENCE_IDS.items()}
    gains = {}
    reported = {}
    for section in ('Drop', 'VirtualDrop', 'GuildDropResult'):
        for entry in get_nested(result, section, 'Items') or []:
            item = entry.get('Item') or {}
            element = item_elements.get(item.get('StaticID'))
            if element:
                gains[element] = gains.get(element, 0) + intv(item.get('Count'))
            now = entry.get('NowItem') or {}
            element = item_elements.get(now.get('StaticID') or item.get('StaticID'))
            if element and now.get('Count') is not None:
                reported[element] = intv(now['Count'], counts[element])
    for element in HUNT_ELEMENTS:
        if element in reported:
            counts[element] = reported[element]
        elif element in gains:
            counts[element] += gains[element]


def pickup_from_login(login_data):
    login_time = date_ms(get_nested(login_data, 'Info', 'LoginTime'))
    candidates = []
    for node in walk(login_data):
        activity_id = node.get('ActivityID')
        if not isinstance(activity_id, str):
            continue
        match = re.search(r'H\d+', activity_id)
        if not match:
            continue
        start = date_ms(node.get('StartTime'))
        end = date_ms(node.get('EndTime'))
        if login_time and start and end and not start <= login_time <= end:
            continue
        suffix = match.group(0)
        priority = 0
        if activity_id == 'Branch{}'.format(suffix):
            priority = 3
        elif activity_id == 'ActivitySignIn{}'.format(suffix):
            priority = 2
        elif activity_id.startswith(('AcyivitySummon', 'ActivitySummon')):
            priority = 1
        if priority:
            candidates.append((priority, start, suffix))
    return max(candidates)[2] if candidates else None


def activity_scene_ids(pickup, db_path=MASTER_DB_PATH):
    if {'ID', 'Chapter'} - table_columns(db_path, 'Scene'):
        return []
    chapter = 'Branch{}'.format(pickup)
    prefix = 'B{}_1_'.format(pickup)
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            rows = [
                str(row[0]) for row in conn.execute(
                    'SELECT ID FROM Scene WHERE Chapter=?', (chapter,))
                if re.fullmatch(r'{}\d+'.format(re.escape(prefix)),
                                str(row[0] or ''))
            ]
        finally:
            conn.close()
    except sqlite3.Error:
        return []
    rows.sort(key=lambda scene_id: intv(scene_id.removeprefix(prefix)))
    return rows


def parse_team(raw):
    members = []
    for item in re.findall(r'\{[^{}]*M:"[^"]+"[^{}]*\}', raw or ''):
        match = re.search(
            r'M:"(?P<sid>[^"]+)"[^}]*?Pos:(?P<pos>\d+)'
            r'[^}]*?LV:(?P<lv>\d+)',
            item)
        if not match:
            continue
        artifact = re.search(r'ArtifactID:"(?P<id>[^"]+)"', item)
        artifact_lv = re.search(r'ArtifactLV:(?P<lv>\d+)', item)
        members.append({
            'sid': match.group('sid'),
            'pos': intv(match.group('pos')),
            'lv': intv(match.group('lv'), 60),
            'artifact_id': artifact.group('id') if artifact else '',
            'artifact_lv': intv(
                artifact_lv.group('lv') if artifact_lv else None, 1),
        })
    return members


def role_skill_ids(role_static_id, conn):
    prefix = str(role_static_id or '').removeprefix('PVP')
    try:
        return [
            str(row[0]) for row in conn.execute(
                'SELECT ID FROM Skill WHERE ID LIKE ? ORDER BY ID',
                ('{}S%'.format(prefix),),
            )
        ]
    except sqlite3.Error:
        return []


def npc_role(static_id, lv=60, artifact_id='', artifact_lv=1,
             skill_ids=None):
    role_id = str(uuid.uuid4())
    role_sid = str(static_id or '')
    skill_ids = skill_ids or []
    role = {
        '_id': role_id,
        'StaticID': role_sid,
        'Exp': 0,
        'LV': intv(lv, 60),
        'AwakenLV': 0,
        'AwakenValue': 0,
        'Star': 6,
        'ImprintLV': 0,
        'Locks': [],
        'IsLock': 0,
        'IsFavorite': 0,
        'IsSelfImprintOpen': 0,
        'IsDispatched': 0,
        'IsSelfImprint': 0,
        'Skills': {'Skills': [
            {'Level': 1, 'StaticID': skill_id}
            for skill_id in skill_ids
        ]},
    }
    if artifact_id:
        role['ArtifactData'] = {
            '_id': '',
            'StaticID': artifact_id,
            'Exp': 0,
            'LV': intv(artifact_lv, 1),
            'Enhance': 0,
            'IsLock': 0,
            'IsNew': 1,
        }
    return role


def npc_camp(scene_id, db_path=MASTER_DB_PATH):
    if {'ID', 'WaveInfoJsonString'} - table_columns(db_path, 'Scene'):
        return None
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute(
                'SELECT WaveInfoJsonString FROM Scene WHERE ID=?',
                (scene_id,),
            ).fetchone()
            if not row:
                return None
            members = parse_team(row[0])
            if not members:
                return None
            role_map = {
                str(member['pos']): npc_role(
                    member['sid'],
                    member['lv'],
                    member.get('artifact_id') or '',
                    member.get('artifact_lv') or 1,
                    role_skill_ids(member['sid'], conn),
                )
                for member in members
            }
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return {
        'Name': '方舟α维安小队',
        'PositionRoleMap': role_map,
    }


def activity_npc_maps(pickup, db_path=MASTER_DB_PATH):
    if {'ID', 'Chapter', 'MyCampTeam'} - table_columns(db_path, 'Scene'):
        return {}
    chapter = 'Branch{}'.format(pickup)
    prefix = 'B{}_1_'.format(pickup)
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            rows = [
                dict(ID=row[0], MyCampTeam=row[1])
                for row in conn.execute(
                    'SELECT ID, MyCampTeam FROM Scene WHERE Chapter=?',
                    (chapter,))
                if row[1]
            ]
        finally:
            conn.close()
    except sqlite3.Error:
        return {}
    rows.sort(key=lambda row: intv(str(row['ID']).removeprefix(prefix)))
    maps = {}
    for row in rows:
        members = parse_team(row['MyCampTeam'])
        if not members:
            continue
        preferred = [m for m in members if m['sid'] == 'AcStory{}'.format(
            pickup)]
        source = preferred or members[:1]
        index = intv(str(row['ID']).rsplit('_', 1)[-1]) - 1
        maps[index] = {
            str(pos): {'StaticID': item['sid'], 'LV': item['lv']}
            for pos, item in enumerate(source)
        }
    return maps


def current_event(login_data):
    pickup = pickup_from_login(login_data)
    if not pickup:
        return None
    return {
        'pickup': pickup,
        'scene_ids': activity_scene_ids(pickup),
        'npc_maps': activity_npc_maps(pickup),
    }


def support_items(login_data):
    counts = {item_id: 0 for item_id in SUPPORT_ITEM_IDS}
    items = get_nested(login_data, 'ItemContainer', 'Items') or []
    counts.update({
        item['StaticID']: intv(item.get('Count'))
        for item in items
        if item.get('StaticID') in counts
    })
    counts['CUID'] = get_nested(login_data, 'Info', 'CUID')
    return counts


def run_guild_support(client, login_data, report):
    sups = support_items(login_data)
    if not sups.get('CUID'):
        return
    data = safe_call(
        client, report, '佣兵团支援', 'GuildHandler.QueryFullGuildData')
    if not isinstance(data, dict):
        return
    aid_items = get_nested(data, 'GuildData', 'GuildAidItemInfoList') or []
    for item in aid_items:
        item_id = item.get('ItemID')
        if item.get('NowCount', 0) >= 8:
            continue
        if sups.get(item_id, 0) < 2:
            continue
        if get_nested(item, 'Requester', 'CUID') == sups['CUID']:
            continue
        if sups['CUID'] in (item.get('SupporterList') or []):
            continue
        result = safe_call(
            client,
            report,
            '佣兵团支援',
            'GuildHandler.SupportGuildAid',
            {'GuildAidItemInfoID': oid(item.get('_id'))},
        )
        if result is not None:
            sups[item_id] -= 2
    owned = {key: sups[key] for key in SUPPORT_ITEM_IDS}
    safe_call(
        client,
        report,
        '佣兵团请求',
        'GuildHandler.RequestGuildAid',
        {'ItemID': min(owned, key=owned.get)},
    )


def donate_guild(client, login_data, report, route, item_id, count, unit_cost):
    section = '佣兵团捐献'
    items = get_nested(login_data, 'ItemContainer', 'Items') or []
    item = next((item for item in items
                 if str(item.get('StaticID')) == item_id), None)
    balance = intv(item.get('Count')) if item is not None else 0
    cost = count * unit_cost
    # The server may return non-JSON for insufficient funds; check locally
    # before sending the request, and never treat JSON errors as shortages.
    if balance < cost:
        return
    result = safe_call(client, report, section, route,
                       {'ItemID': item_id, 'Count': count},
                       report_failure=True)
    if result is not None:
        item['Count'] = balance - cost


def run_guild_daily(client, login_data, report):
    check_in = safe_call(
        client,
        report,
        '佣兵团签到',
        'GuildHandler.GuildMemberCheckIn',
    )
    if check_in is None:
        return

    run_guild_support(client, login_data, report)
    safe_call(
        client,
        report,
        '佣兵团签到',
        'GuildHandler.GuildMemberDayCheckReward',
        report_failure=True,
    )
    donate_guild(client, login_data, report,
                 'GuildHandler.DonateGold', '1', 10, 5000)
    donate_guild(client, login_data, report,
                 'GuildHandler.DonateCourage', '28', 3, 1)


def store_record_map(login_data):
    result = {}
    for record in get_nested(login_data, 'StoreRecordContainer', 'Records') or []:
        static_id = record.get('StaticID')
        if isinstance(static_id, str):
            result[static_id] = record
    return result


def store_bought_today(records, static_id):
    record = records.get(static_id) or {}
    return same_server_day(date_ms(record.get('LastBuyTime')))


def daily_free_summon_limit(login_data, db_path=MASTER_DB_PATH):
    """Base free allowance plus active account/activity summon bonuses."""
    if not Path(db_path).is_file():
        return 1
    conn = None
    try:
        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            'SELECT FreeCount FROM Commodity WHERE ID=?',
            (DAILY_FREE_SUMMON_ID,),
        ).fetchone()
        base_count = max(0, intv(row[0])) if row else 1
        bonuses = conn.execute(
            'SELECT ID, Value FROM ServerStatus '
            'WHERE Type=? AND ConditionValue=?',
            ('SummonTimes', DAILY_FREE_SUMMON_ID),
        )
        return base_count + sum(
            max(0, intv(value)) for static_id, value in bonuses
            if has_active_status(login_data, static_id)
        )
    except sqlite3.Error:
        return 1
    finally:
        if conn is not None:
            conn.close()


def claim_daily_free_summon(client, records, report):
    record = records.get(DAILY_FREE_SUMMON_ID)
    if not record:
        return
    buy_count = intv(record.get('BuyCount'))
    free_limit = daily_free_summon_limit(client.login_data or {})
    count = max(0, free_limit - buy_count)
    result = safe_call(
        client,
        report,
        '每日免费召唤',
        'StoreHandler.BuyCommodity',
        {
            'Record': {
                '_id': oid(record.get('_id')),
                'StaticID': DAILY_FREE_SUMMON_ID,
            },
            'Count': count,
            'SelcetCostItemID': '',
        },
        skip_if=count <= 0,
        report_failure=True,
    )
    if result is not None:
        record['BuyCount'] = buy_count + count


def run_basic_daily(client, login_data, event, report):
    run_guild_daily(client, login_data, report)
    reactor = login_data.get('ArkReactorData') or {}
    lab = login_data.get('ArkStarForceLabData') or {}
    records = store_record_map(login_data)
    month = login_data.get('MonthSignInData') or {}
    activity_id = 'ActivitySignIn{}'.format(event['pickup']) if event else ''
    week_rows = get_nested(
        login_data, 'WeekSignInDataContainer', 'WeekSignInDataList') or []
    week_row = next(
        (row for row in week_rows if row.get('ActivityID') == activity_id),
        {},
    )

    safe_call(
        client,
        report,
        '日常领取',
        'ArkReactorHandler.RewardArkReactor',
        skip_if=date_ms(reactor.get('NextCanReceiveTime')) > now_ms(),
    )
    for route, key in LAB_REWARD_ROUTES:
        ready_time = date_ms(lab.get(key))
        if key == 'NextCanReceiveTesseractTime':
            # Each charge advances the module reward by one day.
            ready_time -= intv(lab.get('TesseractChargeCount')) * 86_400_000
        safe_call(
            client,
            report,
            '星源实验室',
            route,
            skip_if=ready_time > now_ms(),
        )
    safe_call(
        client,
        report,
        '签到',
        'MonthSignInHandler.SignIn',
        skip_if=same_server_day(date_ms(month.get('LastSignInTime'))),
    )
    if activity_id:
        safe_call(
            client,
            report,
            '签到',
            'WeekSignInHandler.SignIn',
            {'ActivityID': activity_id},
            skip_if=same_server_day(date_ms(week_row.get('LastSignInTime'))),
        )
    safe_call(client, report, '月卡礼包', 'ServerStatusHandler.Query')
    claim_daily_free_summon(client, records, report)
    for record, count in DAILY_STORE_PURCHASES:
        static_id = record['StaticID']
        safe_call(
            client,
            report,
            '商店日常',
            'StoreHandler.BuyCommodity',
            {'Record': dict(record), 'Count': count},
            skip_if=store_bought_today(records, static_id),
        )
    abyss_scene = highest_passed_scene(login_data, r'Abyss_(\d+)')[1]
    if abyss_scene:
        safe_call(
            client,
            report,
            '深渊净化',
            'SceneHandler.PurityScene',
            {'StaticID': abyss_scene},
        )
    safe_call(client, report, '友情点', 'SupportFriendHandler.GetReward')


def iter_finished_unrewarded_quests(node):
    if isinstance(node, dict):
        if node.get('IsFinish') is True and node.get('IsRewarded') is False:
            quest_id = node.get('StaticID')
            if quest_id:
                yield quest_id
        for value in node.values():
            yield from iter_finished_unrewarded_quests(value)
    elif isinstance(node, list):
        for item in node:
            yield from iter_finished_unrewarded_quests(item)


def chunks(values, size):
    for start in range(0, len(values), size):
        yield values[start:start + size]


def claim_quest_rewards(client, login_data, event, report):
    quest_ids = list(dict.fromkeys(iter_finished_unrewarded_quests(login_data)))
    for batch in chunks(quest_ids, QUEST_BATCH_SIZE):
        safe_call(
            client,
            report,
            '任务奖励',
            'QuestHandler.RewardQuest',
            {'RewardQuestInfos': [
                {'ID': quest_id, 'Index': 0}
                for quest_id in batch
            ]},
        )

    reward_groups = [
        [{'ID': '{}{}'.format(prefix, value), 'Index': 0}
         for value in values]
        for prefix, values in SCORE_REWARD_IDS
    ]
    if event:
        pickup = event['pickup']
        reward_groups.extend((
            [{'ID': 'Branch{}'.format(pickup), 'Index': 0}]
            + [{'ID': 'Branch{}_{}'.format(pickup, i + 1), 'Index': 0}
               for i in range(BRANCH_REWARD_COUNT)],
            [{'ID': 'Branch{}_Achievement_{}'.format(pickup, i + 1),
              'Index': 0} for i in range(BRANCH_ACHIEVEMENT_COUNT)],
        ))
    for rewards in reward_groups:
        safe_call(
            client,
            report,
            '任务奖励',
            'QuestHandler.RewardQuest',
            {'RewardQuestInfos': rewards},
        )


def battle_pass_id(login_data):
    rows = get_nested(
        login_data, 'BattlePassDataContainer', 'BattlePassDataList') or []
    return rows[0].get('ActivityID') if rows else None


def claim_battle_pass(client, login_data, report):
    activity_id = battle_pass_id(login_data)
    if not activity_id:
        return
    safe_call(
        client,
        report,
        '通行证',
        'BattlePassHandler.GetAllNowRankReward',
        {'ActivityID': activity_id},
    )


def npc_next_times(login_data):
    result = {}
    for item in get_nested(login_data, 'PVPData', 'NPCPVPInfoList') or []:
        npc_id = item.get('NPCID')
        if npc_id is None:
            continue
        result[str(npc_id)] = max(
            date_ms(item.get('NextTime')),
            result.get(str(npc_id), 0),
        )
    return result


def npc_battle_end_data(team, enemy_camp):
    enemy_roles = (enemy_camp or {}).get('PositionRoleMap') or {}
    return {
        'StartBattleInfo': {
            'SceneData': {
                'StaticID': 'PVP',
                'Stars': [0, 0, 0],
                'PassCount': 0,
            },
            'CampData1': team,
            'CampData2': enemy_camp,
            'IsRestart': 0,
            'Round': 0,
            'GM_Wave': 0,
            'IsRepeatAuto': 0,
            'BattleCountDown': -1,
            'IsNPCPVP': 1,
        },
        'Camp2DeadList': [
            oid(role.get('_id')) for _, role in sorted(enemy_roles.items())
        ],
        'Result': 'Win',
        'TurnRole': 0,
        'FinishWave': 0,
    }


def run_npc_and_dispatch(client, login_data, team, report):
    if team:
        for npc_id, next_time in npc_next_times(login_data).items():
            if next_time > now_ms():
                continue
            scene_id = 'HellNPC_{}'.format(npc_id)
            ticket = safe_call(
                client,
                report,
                'NPC',
                'PVPHandler.PVPCheckTicket',
                {'NPCSceneID': scene_id, 'IsRevenge': 0},
            )
            log_id = (ticket or {}).get('LogID')
            enemy_camp = npc_camp(scene_id)
            if not log_id or not enemy_camp:
                continue
            safe_call(
                client,
                report,
                'NPC',
                'PVPHandler.NPCPVPBattleEnd',
                {
                    'NPCSceneID': scene_id,
                    'IsRevenge': 0,
                    'EnemyLogID': log_id,
                    'EndData': npc_battle_end_data(team, enemy_camp),
                },
            )

    quests = get_nested(login_data, 'ArkHighCommandData',
                        'DispatchedQuests') or []
    for quest in quests:
        static_id = quest.get('StaticID')
        if not static_id or date_ms(quest.get('FinishTime')) > now_ms():
            continue
        reward = safe_call(
            client,
            report,
            '派遣',
            'ArkHighCommandHandler.RewardQuest',
            {'QuestStaticID': static_id},
        )
        if reward is None:
            continue
        heroes = (
            get_nested(reward, 'FinishedQuest', 'DispatchedHeroIDs')
            or quest.get('DispatchedHeroIDs')
            or []
        )
        safe_call(
            client,
            report,
            '派遣',
            'ArkHighCommandHandler.DispatchQuest',
            {'Quest': {'StaticID': static_id, 'DispatchedHeroIDs': heroes}},
        )

    timing = login_data.get('TimingMailData') or {}
    safe_call(
        client,
        report,
        '饭点体力',
        'TimingMealHandler.SentMeal',
        skip_if=same_server_day(date_ms(timing.get('LastSentMailTime'))),
    )


def activity_support(client):
    candidates = [int(cuid) for cuid in list_accounts(client.account_path)
                  if cuid.isdecimal() and cuid != client.account]
    if not candidates:
        return None
    support_cuid = random.choice(candidates)
    return {
        'PlayerRoleData': {
            'PlayerInfo': {'CUID': support_cuid},
            'RoleData': {'StaticID': 'H001'},
        },
    }


def finish_scene(client, report, section, scene_id, team, support=None,
                 report_failure=False):
    start_info = {
        'SceneData': {'StaticID': scene_id},
        'CampData1': team,
    }
    if support:
        start_info['Support'] = support
    return safe_call(
        client,
        report,
        section,
        'SceneHandler.FinishScene',
        {
            'BattleEndData': {
                'StartBattleInfo': start_info,
                'Result': 'Win',
            },
        },
        report_failure=report_failure,
    )


def finish_activity_opening(client, event, default_team, report, support=None):
    scene_ids = event['scene_ids'][:12]
    last_scene_id = None
    for index, scene_id in enumerate(scene_ids):
        team = default_team
        if index in event['npc_maps']:
            team = {'PositionRoleMap': event['npc_maps'][index]}
        data = finish_scene(
            client,
            report,
            '活动开图',
            scene_id,
            team,
            support,
            report_failure=index == 0,
        )
        if data is None:
            return last_scene_id
        last_scene_id = scene_id
    return last_scene_id


def urgent_scene_ids(source):
    scene_ids = []
    missions = get_nested(source, 'UrgentMissionContainer', 'Missions') or []
    for mission in missions:
        scene_id = str(mission.get('SceneID') or '').strip()
        if scene_id and scene_id not in scene_ids:
            scene_ids.append(scene_id)
    return scene_ids


def run_urgent_missions(client, source, team, report, support=None, limit=20,
                        essence_counts=None):
    if not team:
        return
    pending = urgent_scene_ids(source)
    finished = set()
    while pending and len(finished) < limit:
        scene_id = pending.pop(0)
        if scene_id in finished:
            continue
        finished.add(scene_id)
        data = finish_scene(client, report, '紧急任务', scene_id, team,
                            support)
        if essence_counts is not None:
            update_hunt_essence_counts(essence_counts, data)
        for new_scene_id in urgent_scene_ids(data):
            if new_scene_id not in finished and new_scene_id not in pending:
                pending.append(new_scene_id)


def run_activity(client, login_data, event, team, report):
    if not event:
        report.warn('活动讨伐未执行：未识别当前活动')
        return
    if not team:
        report.warn('活动讨伐未执行：登录数据里没有可用队伍')
        return
    pickup = event['pickup']
    _, scene_id = highest_passed_scene(
        login_data, r'B{}_1_(\d+)'.format(re.escape(pickup)))
    support = activity_support(client)
    opening_warning_count = len(report.warnings)
    if not scene_id:
        scene_id = finish_activity_opening(
            client, event, team, report, support)
    if not scene_id:
        if len(report.warnings) == opening_warning_count:
            report.warn('活动讨伐未执行：没有可用活动关卡')
        return
    run_urgent_missions(client, login_data, team, report, support)
    index = 0
    while True:
        data = finish_scene(
            client,
            report,
            '活动讨伐',
            scene_id,
            team,
            support,
            report_failure=index == 0,
        )
        if data is None:
            return
        run_urgent_missions(client, data, team, report, support)
        index += 1


def run_hunts(client, login_data, team, report):
    if not team:
        report.warn('讨伐未执行：登录数据里没有可用队伍')
        return
    counts = hunt_essence_counts(login_data)
    run_urgent_missions(client, login_data, team, report, essence_counts=counts)
    index = 0
    while True:
        element = min(HUNT_ELEMENTS, key=counts.get)
        _, scene_id = highest_passed_scene(
            login_data, r'Hunt{}_(\d+)'.format(element))
        if not scene_id:
            report.warn('{}讨伐未执行：没有已通关关卡'.format(HUNT_NAMES[element]))
            return
        data = finish_scene(
            client,
            report,
            '{}讨伐'.format(HUNT_NAMES[element]),
            scene_id,
            team,
            report_failure=index == 0,
        )
        if data is None:
            return
        update_hunt_essence_counts(counts, data)
        run_urgent_missions(client, data, team, report, essence_counts=counts)
        index += 1


def secret_records(login_data):
    return [
        record for record in get_nested(
            login_data, 'StoreRecordContainer', 'Records') or []
        if record.get('Store') == 'SecretShop'
    ]


def _matches_equip_template(template, fields, values):
    if not isinstance(template, dict) or template.keys() - fields.keys() - {'MinSubProps'}:
        return False
    minimums = template.get('MinSubProps', {})
    if not isinstance(minimums, dict) or not (minimums or template.keys() & fields.keys()):
        return False
    for key, actual in fields.items():
        if key not in template:
            continue
        allowed = template[key]
        if not isinstance(allowed, list) or not actual or actual not in allowed:
            return False
    return all(isinstance(limit, (int, float)) and not isinstance(limit, bool)
               and math.isfinite(limit) and key in values and values[key] >= limit
               for key, limit in minimums.items())


def matches_shop_equipment(equip, templates):
    """两种商店共用模板，只接受85级传说（ClassLV=4）。"""
    if not isinstance(equip, dict) or equip.get('ClassLV') not in (4, '4'):
        return False
    static_id = str(equip.get('StaticID') or '')
    if len(static_id) != 5 or static_id[:4] not in SHOP_EQUIPMENT_PREFIXES:
        return False
    part = SHOP_EQUIPMENT_PARTS.get(static_id[-1:])
    if not part:
        return False
    main_prop = get_nested(equip, 'MainProp', 'PropertyType')
    values = {}
    source_values = get_nested(equip, 'SubProps', 'SourceValues')
    if not isinstance(source_values, list):
        source_values = []
    for prop in source_values:
        if not isinstance(prop, dict):
            continue
        try:
            value = float(prop.get('Value'))
        except (TypeError, ValueError):
            continue
        if math.isfinite(value) and isinstance(prop.get('PropertyType'), str):
            values[prop.get('PropertyType')] = value
    fields = {'Part': part, 'MainProp': main_prop, 'Set': equip.get('Set')}
    return any(_matches_equip_template(template, fields, values)
               for template in templates or [])


def desired_secret_item(record, templates=()):
    if intv(record.get('BuyCount')) > 0:
        return False
    items = get_nested(record, 'DropResult', 'Items') or []
    if not items:
        return False
    item = items[0].get('Item')
    if isinstance(item, dict):
        return str(item.get('StaticID') or '') in SECRET_SHOP_ITEMS
    return matches_shop_equipment(items[0].get('Equipment'), templates)


def buy_secret_records(client, records, report, templates=()):
    for record in records:
        if not desired_secret_item(record, templates):
            continue
        data = safe_call(
            client,
            report,
            '神秘商店',
            'StoreHandler.BuyCommodity',
            {'Record': {
                '_id': oid(record.get('_id')),
                'StaticID': record.get('StaticID'),
            }},
        )
        if data is None:
            report.warn('商店未刷满')
            return False
        record['BuyCount'] = intv(record.get('BuyCount')) + 1
    return True


def vip_shop_refresh_limit(login_data, shop, report, db_path=MASTER_DB_PATH):
    """Read the daily allowance for the account's current VIP level."""
    columns = {
        'SecretShop': 'DayRefreshStoreByDiamondCount',
        'RainbowShop': 'CustomEquipRefreshTimes',
    }
    labels = {'SecretShop': '神秘商店', 'RainbowShop': 'rainbowshop'}
    try:
        level = int(get_nested(login_data, 'VIPInfo', 'LV'))
        if not Path(db_path).is_file():
            raise ValueError('缺少 master.db')
        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute(
                'SELECT "{}" FROM VIP WHERE CAST(LV AS INTEGER) = ?'.format(
                    columns[shop]), (level,),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise ValueError('master.db 中没有 VIP{}'.format(level))
        limit = int(row[0])
        if limit < 0:
            raise ValueError('刷新次数为负数')
        return limit
    except (TypeError, ValueError, sqlite3.Error) as exc:
        report.fail('{}刷新次数读取失败'.format(labels[shop]), exc)
        return 0


def run_secret_shop(client, login_data, report, templates=None):
    if templates is None:
        templates = client.config.get('EquipTemplates', [])
    records = secret_records(login_data)
    account_save = login_data.setdefault('AccountSaveData', {})
    refreshes = max(0, intv(account_save.get(
        'RandomStoreDayRefreshCount')))
    refresh_limit = vip_shop_refresh_limit(login_data, 'SecretShop', report)
    while True:
        if not buy_secret_records(client, records, report, templates):
            return
        if refreshes >= refresh_limit:
            return
        data = safe_call(
            client,
            report,
            '神秘商店刷新',
            'StoreHandler.ResetRandomStore',
            {'StoreID': 'SecretShop', 'IsUseGold': 1},
            report_failure=refreshes == 0,
        )
        if not isinstance(data, dict):
            if refreshes == 0:
                report.warn('神秘商店一次都没刷新成功')
            return
        refreshes += 1
        account_save['RandomStoreDayRefreshCount'] = refreshes
        records = data.get('Records')
        if not isinstance(records, list):
            report.warn('神秘商店刷新响应缺少商品列表')
            return


# Daily workflows run under WORKFLOW_LOCK. These budgets reset on process restart.
_rainbow_refreshes = {}
_pvp_rewards = {}


def reserve_rainbowshop_refresh(client, limit):
    day = datetime.now(timezone.utc).date()
    saved_day, count = _rainbow_refreshes.get(client.account, (None, 0))
    if saved_day != day:
        count = 0
    if count >= limit:
        return False
    _rainbow_refreshes[client.account] = (day, count + 1)
    return count + 1


def run_rainbowshop(client, report, templates=None):
    if templates is None:
        templates = client.config.get('EquipTemplates', [])
    if not templates:
        return
    refresh_limit = vip_shop_refresh_limit(
        client.login_data, 'RainbowShop', report)
    payload = {'CommodityID': RAINBOW_SHOP_COMMODITY}
    data = safe_call(client, report, 'rainbowshop查询',
                     'CustomEquipHandler.Query', payload, report_failure=True)
    while isinstance(data, dict):
        equips = get_nested(data, 'Data', 'CustomEquipDropList')
        if not isinstance(equips, list):
            report.warn('rainbowshop响应缺少装备列表')
            return
        for item_index, item in enumerate(equips):
            if not isinstance(item, dict) or not matches_shop_equipment(
                    item.get('Equipment'), templates):
                continue
            result = safe_call(
                client, report, 'rainbowshop装备购买', 'StoreHandler.BuyCommodity',
                {'Record': {'StaticID': RAINBOW_SHOP_COMMODITY},
                 'Count': 1, 'ItemIndex': item_index}, report_failure=True)
            if result is None:
                report.warn('rainbowshop装备购买未完成')
                return
            # 购买成功后刷新，避免把已购买的旧列表留到下次运行。
            break
        refresh_count = reserve_rainbowshop_refresh(client, refresh_limit)
        if not refresh_count:
            return
        data = safe_call(client, report, 'rainbowshop刷新',
                         'CustomEquipHandler.RefreshEquip', payload,
                         report_failure=True)
        # 最后一次刷新只留下新列表，下次运行查询时再判断购买。
        if refresh_count >= refresh_limit:
            return


def run_daily_cleanup(client, login_data):
    if not isinstance(login_data, dict):
        raise GameRequestError('登录响应缺失，无法执行日常')
    report = DailyReport()
    event = current_event(login_data)
    team = first_team(login_data)

    run_basic_daily(client, login_data, event, report)
    run_npc_and_dispatch(client, login_data, team, report)
    if has_active_status(login_data, HUNT_STATUS_ID):
        run_hunts(client, login_data, team, report)
    else:
        run_activity(client, login_data, event, team, report)
    templates = client.config.get('EquipTemplates', [])
    run_secret_shop(client, login_data, report, templates)
    run_rainbowshop(client, report, templates)
    claim_battle_pass(client, login_data, report)
    claim_quest_rewards(client, login_data, event, report)
    return {'warnings': report.warnings}


def pvp_reward_window(now):
    now = now.astimezone(timezone.utc)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start = midnight.replace(hour=21)
    if now.weekday() != 6 or now < start:
        return None
    return start, midnight + timedelta(days=1)


def pvp_reward_status(result, week):
    """Accept explicit flags for the target week from either response shape."""
    pvp = result.get('PVPData') or {}
    rows = [result.get('LastWeekInfo'), pvp.get('LastWeekInfo')]
    rows.extend(pvp.get('Last4WeekInfoList') or [])
    flags = [row['IsChoosedReward'] for row in rows
             if isinstance(row, dict) and row.get('Week') == week
             and isinstance(row.get('IsChoosedReward'), bool)]
    if True in flags:
        return True
    return False if False in flags else None


def enter_pvp(client):
    data = client.call(
        'PVPHandler.QueryPVPData', attempts=1, login_attempts=1)
    rank = (data.get('PVPData') or {}).get('PVPRankInfo') or {}
    week = rank.get('RankWeek')
    info = rank.get('PVPInfo') or {}
    if not isinstance(week, int) or info.get('NowWeek') != week:
        raise GameRequestError('Arena week has not synchronized')
    return data, week


def claim_pvp_week_reward(client, data, week):
    target = week - 1
    if pvp_reward_status(data, target) is True:
        return 'already claimed'
    try:
        result = client.call_once(
            'PVPHandler.ChoosePVPWeekReward', {'ItemStaticID': '2'})
    except Exception:
        # Already-claimed responses can be plain text; a timeout can also
        # follow a successful claim. Verify state instead of claiming again.
        result = {}
    if pvp_reward_status(result, target) is True:
        return 'claimed diamonds'
    data = client.call(
        'PVPHandler.QueryPVPData', attempts=1, login_attempts=1)
    if pvp_reward_status(data, target) is True:
        return 'claim confirmed'
    raise GameRequestError('Weekly reward is not confirmed claimed')


def run_pvp_rewards():
    now = datetime.now(timezone.utc)
    window = pvp_reward_window(now)
    if window is None:
        return [], []
    start, deadline = window
    last_round = now + PVP_RETRY_INTERVAL >= deadline
    window_id = start.date().isoformat()
    messages, entry_reports = [], []
    for account in list_accounts():
        state = _pvp_rewards.get(account)
        if not state or state['window'] != window_id:
            state = _pvp_rewards[account] = {'window': window_id}
        if state.get('done'):
            continue
        week = None
        if datetime.now(timezone.utc) < deadline:
            try:
                client = get_game_client(account=account)
                with client.request_deadline(deadline.timestamp()):
                    data, week = enter_pvp(client)
                    if client.account != account:
                        _pvp_rewards[client.account] = _pvp_rewards.pop(account)
                        account = client.account
                    status = claim_pvp_week_reward(client, data, week)
                state['done'] = True
                messages.append('{}: {}'.format(account, status))
            except Exception as exc:
                retry_status = 'final attempt failed' if last_round else 'retry in 8 minutes'
                messages.append(f'{account}: {retry_status}: {exc}')

        entry_status = state.get('entry_status')
        if entry_status != 'confirmed':
            if week is not None:
                state['entry_status'] = 'confirmed'
                entry_reports.append(f'{account} JJC 进场成功（第 {week} 周）')
            elif last_round and entry_status != 'failed':
                state['entry_status'] = 'failed'
                entry_reports.append(f'{account} JJC 本周未能确认进场，重试已结束')
            elif entry_status is None:
                state['entry_status'] = 'pending'
                entry_reports.append(f'{account} JJC 进场未确认，将继续重试')
    return messages, entry_reports
