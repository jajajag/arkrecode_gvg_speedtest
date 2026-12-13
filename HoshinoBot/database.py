import hashlib
import importlib
import json
import math
import sqlite3
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

try:
    from ..Frida.helper import num
except ImportError:
    from Frida.helper import num

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / 'data'
DATA_DB_PATH = DATA_DIR / 'data.db'
MASTER_DB_PATH = DATA_DIR / 'master.db'
ALIAS_PATH = DATA_DIR / 'character_dic.json'

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS gvg_rounds (
    battle_id TEXT NOT NULL,
    round_idx INTEGER NOT NULL,
    start_ts INTEGER NOT NULL,
    atk_cuid INTEGER,
    atk_name TEXT,
    atk_guild TEXT,
    def_cuid INTEGER,
    def_name TEXT,
    def_guild TEXT,
    win INTEGER NOT NULL,
    PRIMARY KEY (battle_id, round_idx)
);
CREATE TABLE IF NOT EXISTS gvg_units (
    battle_id TEXT NOT NULL,
    round_idx INTEGER NOT NULL,
    side TEXT NOT NULL,
    pos INTEGER NOT NULL,
    role_id TEXT NOT NULL,
    star INTEGER,
    awaken INTEGER,
    imprint INTEGER,
    dead INTEGER NOT NULL,
    PRIMARY KEY (battle_id, round_idx, side, pos)
);
CREATE TABLE IF NOT EXISTS plugin_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_gvg_rounds_recent
    ON gvg_rounds(start_ts);
CREATE TABLE IF NOT EXISTS pvp_equips (
    equip_id TEXT PRIMARY KEY,
    cuid INTEGER, player_name TEXT,
    equip_type TEXT, static_id TEXT, set_name TEXT,
    class_lv INTEGER, lv INTEGER, main_prop TEXT, main_value REAL,
    sub1_prop TEXT, sub1_value REAL, sub2_prop TEXT, sub2_value REAL,
    sub3_prop TEXT, sub3_value REAL, sub4_prop TEXT, sub4_value REAL
);
CREATE TABLE IF NOT EXISTS gvg_defence (
    id INTEGER PRIMARY KEY,
    match_date TEXT NOT NULL,
    cuid INTEGER NOT NULL,
    name TEXT NOT NULL,
    avatar_role_id TEXT,
    defence_team_json TEXT,
    UNIQUE (match_date, cuid)
);
CREATE TABLE IF NOT EXISTS gvg_defence_units (
    defence_id INTEGER NOT NULL REFERENCES gvg_defence(id) ON DELETE CASCADE,
    team INTEGER NOT NULL CHECK (team IN (1, 2)),
    pos INTEGER NOT NULL,
    role_id TEXT NOT NULL,
    lv INTEGER,
    star INTEGER,
    awaken_lv INTEGER,
    imprint_lv INTEGER,
    is_self_imprint INTEGER,
    artifact_id TEXT,
    artifact_lv INTEGER,
    skill_levels TEXT,
    sets TEXT,
    shoes_prop TEXT, shoes_value REAL,
    ring_prop TEXT, ring_value REAL,
    necklace_prop TEXT, necklace_value REAL,
    hp INTEGER NOT NULL,
    speed INTEGER,
    defence INTEGER,
    effect_hit_pct INTEGER,
    resistance_pct INTEGER,
    attack INTEGER,
    critical_rate_pct INTEGER,
    critical_damage_pct INTEGER,
    PRIMARY KEY (defence_id, team, pos)
);
CREATE TABLE IF NOT EXISTS gvg_members (
    match_id TEXT NOT NULL,
    match_date TEXT NOT NULL,
    cuid INTEGER NOT NULL,
    name TEXT NOT NULL,
    avatar_role_id TEXT,
    guild_name TEXT NOT NULL,
    max_speed TEXT,
    info TEXT,
    PRIMARY KEY (match_id, cuid)
);
CREATE INDEX IF NOT EXISTS idx_gvg_members_cuid_match
    ON gvg_members(cuid, match_id);
"""

def today():
    return datetime.now(timezone.utc).strftime('%Y-%m-%d')


def now_ms():
    return int(time.time() * 1000)


def connect_data(path=DATA_DB_PATH):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA busy_timeout = 30000')
    conn.execute('PRAGMA foreign_keys = ON')
    return conn


def init_database(path=DATA_DB_PATH):
    conn = connect_data(path)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables & {'gvg_current_members', 'gvg_snapshots', 'gvg_defences', 'pvp_meta'}:
            raise ValueError('检测到旧数据库，请先运行 migrate_gvg_db.py 并替换生成的新库')
        if 'gvg_members' in tables and 'match_id' not in {
                row[1] for row in conn.execute('PRAGMA table_info(gvg_members)')}:
            raise ValueError('检测到旧版 gvg_members，需先备份并迁移旧情报表')
        if 'gvg_defence' in tables and {'team_data', 'match_id'} & {
                row[1] for row in conn.execute('PRAGMA table_info(gvg_defence)')}:
            raise ValueError('检测到旧版防守表，请先运行 migrate_gvg_db.py')
        if 'pvp_equips' in tables and 'observed_at' in {
                row[1] for row in conn.execute('PRAGMA table_info(pvp_equips)')}:
            raise ValueError('检测到旧版装备时间戳，请先运行 migrate_gvg_db.py')
        conn.executescript('BEGIN IMMEDIATE;\n' + SCHEMA_SQL)
        additions = {
            'gvg_defence': {'defence_team_json': 'TEXT'},
            'gvg_defence_units': dict.fromkeys((
                'speed', 'defence', 'effect_hit_pct', 'resistance_pct',
                'attack', 'critical_rate_pct', 'critical_damage_pct',
            ), 'INTEGER'),
        }
        for table, new_columns in additions.items():
            columns = {row['name'] for row in conn.execute(f'PRAGMA table_info({table})')}
            for column, sql_type in new_columns.items():
                if column not in columns:
                    conn.execute(f'ALTER TABLE {table} ADD COLUMN {column} {sql_type}')
        conn.commit()
    finally:
        conn.close()


def meta_get(conn, key):
    row = conn.execute(
        'SELECT value FROM plugin_meta WHERE key = ?', (key,)).fetchone()
    return row['value'] if row else None


def meta_set(conn, key, value):
    conn.execute(
        'INSERT INTO plugin_meta(key, value) VALUES (?, ?) '
        'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
        (key, str(value)),
    )


def save_member_match(match_id, target_guild, enemy_guild, members,
                      db_path=DATA_DB_PATH):
    """Keep one member row per war; refreshes preserve handwritten fields."""
    init_database(db_path)
    conn = connect_data(db_path)
    try:
        conn.execute('BEGIN IMMEDIATE')
        match_date = today()
        for member in members:
            cuid = int(member['cuid'])
            previous = conn.execute('''
                SELECT max_speed FROM gvg_members
                WHERE cuid=? AND max_speed IS NOT NULL AND max_speed<>''
                ORDER BY CAST(substr(match_id, 1, instr(match_id, '~') - 1) AS INTEGER) DESC,
                         CAST(substr(match_id, instr(match_id, '~') + 1) AS INTEGER) DESC
                LIMIT 1
            ''', (cuid,)).fetchone()
            speed = previous['max_speed'] if previous else None
            conn.execute('''
                INSERT INTO gvg_members(
                    match_id, match_date, cuid, name, avatar_role_id,
                    guild_name, max_speed, info
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
                ON CONFLICT(match_id, cuid) DO UPDATE SET
                    name=excluded.name,
                    avatar_role_id=excluded.avatar_role_id,
                    guild_name=excluded.guild_name
            ''', (match_id, match_date, cuid, member['name'],
                  member['avatar_role_id'], enemy_guild['name'], speed))
        meta_set(conn, 'sub_current_match_id', match_id)
        meta_set(conn, 'sub_target_guild_id', target_guild['id'])
        meta_set(conn, 'sub_target_guild_name', target_guild['name'])
        meta_set(conn, 'sub_enemy_guild_id', enemy_guild['id'])
        meta_set(conn, 'sub_enemy_guild_name', enemy_guild['name'])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def clear_current_member_match(db_path=DATA_DB_PATH):
    """A confirmed unmatched target has no current players to query."""
    init_database(db_path)
    conn = connect_data(db_path)
    try:
        with conn:
            for key in ('sub_current_match_id', 'sub_enemy_guild_id',
                        'sub_enemy_guild_name'):
                meta_set(conn, key, '')
    finally:
        conn.close()


def save_player_equipment(card, cuid, name, db_path=DATA_DB_PATH):
    conn = connect_data(db_path)
    try:
        with conn:
            return save_equipment_rows(conn, card_equipment(card, cuid, name))
    finally:
        conn.close()


def save_battle_rows(rows, db_path=DATA_DB_PATH, conn=None):
    if not rows:
        return False
    owns_connection = conn is None
    if owns_connection:
        init_database(db_path)
        conn = connect_data(db_path)
    battle_id = rows[0]['battle_id']
    try:
        conn.execute('BEGIN IMMEDIATE')
        exists = conn.execute(
            'SELECT 1 FROM gvg_rounds WHERE battle_id = ? LIMIT 1',
            (battle_id,),
        ).fetchone()
        if exists:
            conn.rollback()
            return False
        for row in rows:
            conn.execute(
                '''
                INSERT INTO gvg_rounds(
                    battle_id, round_idx, start_ts,
                    atk_cuid, atk_name, atk_guild,
                    def_cuid, def_name, def_guild, win
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''',
                (row['battle_id'], row['round_idx'], row['start_ts'],
                 row['atk_cuid'], row['atk_name'], row['atk_guild'],
                 row['def_cuid'], row['def_name'], row['def_guild'],
                 int(row['win'])),
            )
            for side, team in (('atk', row['atk_team']),
                               ('def', row['def_team'])):
                conn.executemany(
                    '''
                    INSERT INTO gvg_units(
                        battle_id, round_idx, side, pos, role_id,
                        star, awaken, imprint, dead
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ''',
                    [(row['battle_id'], row['round_idx'], side, unit['pos'],
                      unit['role_id'], unit['star'], unit['awaken'],
                      unit['imprint'], int(unit['dead'])) for unit in team],
                )
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        if owns_connection:
            conn.close()


def existing_battle_ids(battle_ids, db_path=DATA_DB_PATH, conn=None):
    battle_ids = list(battle_ids)
    if not battle_ids:
        return set()
    owns_connection = conn is None
    if owns_connection:
        init_database(db_path)
        conn = connect_data(db_path)
    try:
        existing = set()
        batch_size = 900
        for start in range(0, len(battle_ids), batch_size):
            batch = battle_ids[start:start + batch_size]
            placeholders = ','.join('?' for _ in batch)
            existing.update(row['battle_id'] for row in conn.execute(
                'SELECT DISTINCT battle_id FROM gvg_rounds '
                'WHERE battle_id IN ({})'.format(placeholders),
                batch,
            ))
        return existing
    finally:
        if owns_connection:
            conn.close()


EQUIP_COLUMNS = (
    'equip_id', 'cuid', 'player_name', 'equip_type', 'static_id', 'set_name',
    'class_lv', 'lv', 'main_prop', 'main_value',
    'sub1_prop', 'sub1_value', 'sub2_prop', 'sub2_value',
    'sub3_prop', 'sub3_value', 'sub4_prop', 'sub4_value',
)
EQUIP_UPSERT = (
    'INSERT INTO pvp_equips (' + ','.join(EQUIP_COLUMNS) + ') VALUES ('
    + ','.join('?' for _ in EQUIP_COLUMNS) + ') ON CONFLICT(equip_id) DO UPDATE SET '
    + ','.join(f'{key}=excluded.{key}' for key in EQUIP_COLUMNS if key != 'equip_id')
    + ' WHERE COALESCE(excluded.lv,0) > COALESCE(pvp_equips.lv,0)'
)


def _card_stat(prop, *, main=False):
    if not isinstance(prop, dict):
        return None
    kind = prop.get('PropertyType')
    raw = prop.get('SValue', prop.get('Value')) if main else _equipment_prop_value(prop)
    value = num(raw, math.nan)
    if (not isinstance(kind, str) or not kind.strip() or isinstance(raw, bool)
            or not math.isfinite(value) or value <= 0):
        return None
    return kind, value


def _card_stats(equip):
    if not isinstance(equip, dict):
        return None
    main = _card_stat(equip.get('MainProp'), main=True)
    subs = equip.get('SubProps')
    props = subs.get('SourceValues') if isinstance(subs, dict) else None
    if not main or not isinstance(props, list) or not 1 <= len(props) <= 4:
        return None
    try:
        grade = int(equip.get('ClassLV') or 0)
        level = int(equip.get('LV') or 0)
    except (ValueError, TypeError, OverflowError):
        return None
    if len(props) < (4 if level >= 15 else grade):
        return None
    stats = [_card_stat(prop) for prop in props]
    if None in stats or len({kind for kind, _ in stats}) != len(stats):
        return None
    # Redacted responses may retain only flat and percentage HP.
    if all(kind in ('HPValue', 'HPRate') for kind, _ in stats):
        return None
    return main, stats


def card_equipment(card, cuid, name):
    pvp = ((card.get('PVPInfo') or {}).get('DefenceTeam') or {}).get('PositionRoleMap') or {}
    roles = list(pvp.values())
    roles.extend(item.get('Role') or {} for item in
                 (card.get('BattleSupportData') or {}).get('RoleDataList') or [])
    for role in roles:
        for part, equip in (role.get('EquipmentMap') or {}).items():
            stats = _card_stats(equip)
            if stats is None:
                continue
            main, props = stats
            identity = equip.get('_id')
            if isinstance(identity, dict):
                identity = identity.get('$oid') or identity.get('$id')
            if not identity:
                # Older snapshots can lack IDs; keep them with stable player-scoped keys.
                digest = hashlib.sha256(json.dumps(equip, sort_keys=True).encode()).hexdigest()
                identity = f'legacy:{cuid}:{part}:{digest}'
            row = [str(identity), int(cuid), str(name), part,
                   equip.get('StaticID'), equip.get('Set'), equip.get('ClassLV'),
                   int(equip.get('LV') or 0), *main]
            for prop in props:
                row.extend(prop)
            row.extend(['', None] * (4 - len(props)))
            yield tuple(row)


def save_equipment_rows(conn, rows):
    before = conn.total_changes
    conn.executemany(EQUIP_UPSERT, rows)
    return conn.total_changes - before


_STATS_LOCK = threading.Lock()
_MASTER_SIGNATURE = None


def _stats_source(master_path):
    global _MASTER_SIGNATURE
    prefix = __package__.rsplit('.', 1)[0] + '.' if '.' in __package__ else ''
    helper = importlib.import_module(prefix + 'Frida.helper')
    path = Path(master_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f'计算防守生命需要 master.db：{path}；迁移时可用 --master-db 指定')
    stat = path.stat()
    signature = (str(path), stat.st_mtime_ns, stat.st_size)
    if _MASTER_SIGNATURE != signature or helper.MASTER is None or helper.MASTER.path.resolve() != path:
        helper.MASTER = None
        _MASTER_SIGNATURE = None
        helper.load_master_data(path)
        _MASTER_SIGNATURE = signature
    return helper


def _equipment_prop_value(prop):
    return prop.get('Value', prop.get('SValue'))


def _defence_role_for_panel(role):
    """Adapt defence equipment to the stat calculator without changing the snapshot."""
    equipment = {}
    for part, equip in (role.get('EquipmentMap') or {}).items():
        main = equip.get('MainProp') or {}
        subprops = equip.get('SubProps') or {}
        equipment[part] = {
            **equip,
            'MainProp': {**main, 'SValue': _equipment_prop_value(main)},
            'SubProps': {
                **subprops,
                'SourceValues': [
                    {**prop, 'Value': _equipment_prop_value(prop)}
                    for prop in subprops.get('SourceValues') or []
                ],
            },
        }
    return {**role, 'EquipmentMap': equipment}


def has_full_defence_stats(role, own_camp):
    equipment = role.get('EquipmentMap')
    if not isinstance(equipment, dict) or not (role.get('LV') or role.get('Level')):
        return False
    if not equipment:
        return own_camp
    has_non_hp_substat = False
    for equip in equipment.values():
        main = equip.get('MainProp') or {}
        main_value = num(_equipment_prop_value(main), math.nan)
        if not main.get('PropertyType') or not math.isfinite(main_value):
            return False
        substats = (equip.get('SubProps') or {}).get('SourceValues')
        if not isinstance(substats, list) or (not own_camp and not substats):
            return False
        for prop in substats:
            kind = prop.get('PropertyType')
            value = num(_equipment_prop_value(prop), math.nan)
            if not kind or not math.isfinite(value):
                return False
            if value and kind not in ('HPValue', 'HPRate'):
                has_non_hp_substat = True
    # Enemy responses can include HP and equipment main stats with other substats hidden.
    return own_camp or has_non_hp_substat


def defence_unit_rows(teams, master_path=MASTER_DB_PATH, *, own_camp=False):
    """Calculate the available panel stats for each defence role."""
    rows = []
    with _STATS_LOCK:
        helper = _stats_source(master_path)
        master = helper.MASTER
        for team, key in ((1, 'FirstTeam'), (2, 'SecondTeam')):
            entries = sorted(((teams.get(key) or {}).get('PositionRoleMap') or {}).items(),
                             key=lambda item: int(item[0]))
            if len(entries) > 3:
                raise ValueError('每半场防守角色不能超过三人')
            stats = helper.calculate_team_stats([_defence_role_for_panel(role) for _, role in entries])
            for (pos, role), panel in zip(entries, stats):
                equipment = role.get('EquipmentMap') or {}
                counts = Counter((equipment.get(part) or {}).get('Set') for part in
                                 ('Weapon', 'Head', 'Body', 'Shoes', 'Ring', 'Necklace'))
                sets = []
                for set_id, count in counts.most_common():
                    if not set_id:
                        continue
                    need = max(int((master.equipment_sets.get(set_id) or {}).get('Count') or 99), 1)
                    active = count // need
                    if active:
                        sets.extend([set_id] * active)
                bond = role.get('ArtifactData') or {}
                skills = (role.get('Skills') or {}).get('Skills') or []
                levels = ','.join(str(int(skill['Level']) - 1) if skill.get('Level') is not None else '?'
                                  for skill in skills[:3])
                row = [team, int(pos), role['StaticID'], role.get('LV', role.get('Level')),
                       role.get('Star'), role.get('AwakenLV'), role.get('ImprintLV'),
                       int(role['IsSelfImprint']) if 'IsSelfImprint' in role else None,
                       bond.get('StaticID'), bond.get('LV'), levels, ','.join(sets)]
                for part in ('Shoes', 'Ring', 'Necklace'):
                    prop = (equipment.get(part) or {}).get('MainProp') or {}
                    value = prop.get('SValue', _equipment_prop_value(prop))
                    row.extend((prop.get('PropertyType'), num(value, None)))
                row.append(round(panel['HP']))
                if role['StaticID'] in master.roles and has_full_defence_stats(role, own_camp):
                    row.extend((round(panel['Speed']), round(panel['Defence']),
                                round(panel['EffectHitRate'] * 100),
                                round(panel['ResistanceRate'] * 100),
                                round(panel['Attack']), round(panel['CriticalRate'] * 100),
                                round(panel['CriticalDamageRate'] * 100)))
                else:
                    row.extend((None,) * 7)
                rows.append(tuple(row))
    return rows


def insert_defence(conn, match_date, cuid, name, avatar, teams, master_path=MASTER_DB_PATH,
                   *, own_camp=False):
    units = defence_unit_rows(teams, master_path, own_camp=own_camp)
    team_json = json.dumps(teams, ensure_ascii=False, separators=(',', ':'))
    conn.execute('DELETE FROM gvg_defence WHERE match_date=? AND cuid=?', (match_date, int(cuid)))
    cursor = conn.execute(
        'INSERT INTO gvg_defence(match_date,cuid,name,avatar_role_id,defence_team_json) '
        'VALUES (?,?,?,?,?)', (match_date, int(cuid), name, avatar, team_json),
    )
    defence_id = cursor.lastrowid
    conn.executemany(
        'INSERT INTO gvg_defence_units '
        '(defence_id, team, pos, role_id, lv, star, awaken_lv, imprint_lv, is_self_imprint, '
        'artifact_id, artifact_lv, skill_levels, sets, shoes_prop, shoes_value, ring_prop, '
        'ring_value, necklace_prop, necklace_value, hp, speed, defence, effect_hit_pct, resistance_pct, '
        'attack, critical_rate_pct, critical_damage_pct) '
        'VALUES (' + ','.join('?' for _ in range(27)) + ')',
        ((defence_id, *row) for row in units),
    )


def save_defence_match(players, db_path=DATA_DB_PATH, match_date=None, *, own_camp=False):
    if not players:
        return
    match_date = match_date or today()
    conn = connect_data(db_path)
    try:
        with conn:
            conn.execute('DELETE FROM gvg_defence WHERE match_date=?', (match_date,))
            for player in players:
                info = player['PlayerInfo']
                insert_defence(conn, match_date, info['CUID'], str(info.get('Name') or info['CUID']),
                               str(info.get('LeaderSID') or ''), player['DefenceTeamData'],
                               own_camp=own_camp)
    finally:
        conn.close()
