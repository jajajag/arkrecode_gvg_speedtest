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
CREATE INDEX IF NOT EXISTS idx_gvg_rounds_recent ON gvg_rounds(start_ts);
CREATE TABLE IF NOT EXISTS gvg_equips (
    equip_id TEXT PRIMARY KEY NOT NULL,
    cuid INTEGER NOT NULL,
    equip_type TEXT NOT NULL,
    set_name TEXT, class_lv INTEGER,
    lv INTEGER NOT NULL, detail_lv INTEGER,
    main_prop TEXT, main_value REAL,
    sub1_prop TEXT, sub1_value REAL, sub2_prop TEXT, sub2_value REAL,
    sub3_prop TEXT, sub3_value REAL, sub4_prop TEXT, sub4_value REAL
);
CREATE INDEX IF NOT EXISTS idx_equips_owner ON gvg_equips(cuid);
CREATE TABLE IF NOT EXISTS gvg_defence (
    id INTEGER PRIMARY KEY, account TEXT NOT NULL,
    match_id TEXT NOT NULL, match_date TEXT NOT NULL,
    guild_id TEXT NOT NULL, guild_name TEXT, enemy_id TEXT, enemy_name TEXT,
    own_camp INTEGER NOT NULL,
    cuid INTEGER NOT NULL, name TEXT NOT NULL, avatar_role_id TEXT,
    max_speed TEXT, info TEXT,
    UNIQUE(account, guild_id, match_id, own_camp, cuid)
);
CREATE INDEX IF NOT EXISTS idx_defence_history ON gvg_defence(guild_id, cuid, match_date);
CREATE TABLE IF NOT EXISTS gvg_defence_units (
    defence_id INTEGER NOT NULL REFERENCES gvg_defence(id) ON DELETE CASCADE,
    team INTEGER NOT NULL CHECK(team IN (1,2)),
    pos INTEGER NOT NULL, role_id TEXT NOT NULL, lv INTEGER, star INTEGER,
    awaken_lv INTEGER, imprint_lv INTEGER, is_self_imprint INTEGER,
    artifact_id TEXT, artifact_lv INTEGER, skills TEXT NOT NULL,
    weapon_id TEXT REFERENCES gvg_equips(equip_id),
    head_id TEXT REFERENCES gvg_equips(equip_id),
    body_id TEXT REFERENCES gvg_equips(equip_id),
    necklace_id TEXT REFERENCES gvg_equips(equip_id),
    ring_id TEXT REFERENCES gvg_equips(equip_id),
    shoes_id TEXT REFERENCES gvg_equips(equip_id),
    PRIMARY KEY(defence_id, team, pos)
);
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
        conn.executescript(SCHEMA_SQL)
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


PARTS = ('Weapon', 'Head', 'Body', 'Necklace', 'Ring', 'Shoes')
HP_PROPS = {'HPValue', 'HPRate'}
EQUIP_COLUMNS = (
    'equip_id', 'cuid', 'equip_type', 'set_name', 'class_lv',
    'lv', 'detail_lv', 'main_prop', 'main_value',
    'sub1_prop', 'sub1_value', 'sub2_prop', 'sub2_value',
    'sub3_prop', 'sub3_value', 'sub4_prop', 'sub4_value',
)
EQUIP_UPSERT = (
    'INSERT INTO gvg_equips (' + ','.join(EQUIP_COLUMNS) + ') VALUES ('
    + ','.join('?' for _ in EQUIP_COLUMNS) + ') ON CONFLICT(equip_id) DO UPDATE SET '
    + ','.join(f'{key}=excluded.{key}' for key in EQUIP_COLUMNS[1:])
)


def _stat(prop, main=False):
    if not isinstance(prop, dict):
        return None
    kind = prop.get('PropertyType')
    raw = prop.get('SValue' if main else 'Value')
    if raw is None:
        raw = prop.get('Value' if main else 'SValue')
    value = num(raw, math.nan)
    if (not isinstance(kind, str) or not kind.strip() or isinstance(raw, bool)
            or not math.isfinite(value) or value <= 0):
        return None
    return kind, value


def _substats(row):
    return {row[f'sub{i}_prop']: row[f'sub{i}_value'] for i in range(1, 5)
            if row[f'sub{i}_prop']}


def _equipment_row(equip, cuid, part, *, trusted=False):
    if not isinstance(equip, dict) or not equip or part not in PARTS:
        return None
    identity = equip.get('_id')
    if isinstance(identity, dict):
        identity = identity.get('$oid') or identity.get('$id')
    if not identity:
        # Only identical anonymous snapshots can be safely matched.
        digest = hashlib.sha256(json.dumps(equip, sort_keys=True).encode()).hexdigest()
        identity = f'anonymous:{cuid}:{part}:{digest}'
    level = int(equip.get('LV') or 0)
    grade = int(equip.get('ClassLV') or 0)
    main = _stat(equip.get('MainProp'), main=True)
    subs = equip.get('SubProps')
    raw = subs.get('SourceValues') if isinstance(subs, dict) else None
    props = [_stat(p) for p in raw] if isinstance(raw, list) else []
    values = dict(p for p in props if p)
    if len(values) > 4:
        raise ValueError('装备副属性超过四条')
    full = (main and isinstance(raw, list) and len(values) == len(props)
            and len(values) >= (4 if level >= 15 else grade)
            and (trusted or values.keys() - HP_PROPS))
    return dict(equip_id=str(identity), cuid=int(cuid), equip_type=part,
                set_name=equip.get('Set'),
                class_lv=grade, lv=level, detail_lv=level if full else None,
                main_prop=main[0] if main else None, main_value=main[1] if main else None,
                props=values)


def _save_equip(conn, row):
    if row is None:
        return None
    row = row.copy()
    identity = row['equip_id']
    old = conn.execute('SELECT * FROM gvg_equips WHERE equip_id=?', (identity,)).fetchone()
    props = row.pop('props')
    if old:
        if old['cuid'] != row['cuid'] or old['equip_type'] != row['equip_type']:
            raise ValueError('同一装备 ID 的持有人或部位冲突')
        previous = _substats(old)
        if row['lv'] < old['lv']:
            if row['detail_lv'] is None or (old['detail_lv'] is not None
                                            and old['detail_lv'] >= row['detail_lv']):
                return identity
            # Keep the latest level and HP, even if only an earlier card has other rolls.
            row['lv'] = old['lv']
            row['main_prop'], row['main_value'] = old['main_prop'], old['main_value']
            props.update({k: v for k, v in previous.items() if k in HP_PROPS})
            if len(props) > 4:
                return identity
        elif row['lv'] == old['lv']:
            if old['detail_lv'] == old['lv'] and (row['detail_lv'] is None
                                                   or len(props) <= len(previous)):
                return identity
            if row['detail_lv'] is None:
                if not (props.keys() - previous.keys() or
                        any(row[k] and not old[k] for k in ('main_prop', 'set_name'))):
                    return identity
        if row['detail_lv'] is None:
            # A newer HP-only snapshot cannot confirm older non-HP rolls.
            # Retain them as historical evidence, never as a complete new panel.
            row['detail_lv'] = old['detail_lv']
            for key, value in previous.items():
                if len(props) < 4:
                    props.setdefault(key, value)
        for key in ('set_name', 'class_lv', 'main_prop', 'main_value'):
            row[key] = row[key] or old[key]
    for i, (kind, value) in enumerate(props.items(), 1):
        row[f'sub{i}_prop'] = kind
        row[f'sub{i}_value'] = value
    conn.execute(EQUIP_UPSERT, [row.get(k) for k in EQUIP_COLUMNS])
    return identity


def save_player_equipment(card, cuid, db_path=DATA_DB_PATH):
    pvp = ((card.get('PVPInfo') or {}).get('DefenceTeam') or {}).get('PositionRoleMap') or {}
    roles = list(pvp.values())
    roles.extend(item.get('Role') or {} for item in
                 (card.get('BattleSupportData') or {}).get('RoleDataList') or [])
    conn = connect_data(db_path)
    try:
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            for role in roles:
                for part, equip in (role.get('EquipmentMap') or {}).items():
                    row = _equipment_row(equip, cuid, part)
                    if row and (row['detail_lv'] is not None or conn.execute(
                            'SELECT 1 FROM gvg_equips WHERE equip_id=? AND lv<?',
                            (row['equip_id'], row['lv'])).fetchone()):
                        _save_equip(conn, row)
            return conn.total_changes
    finally:
        conn.close()


_STATS_LOCK = threading.Lock()
_MASTER_SIGNATURE = None


def _stats_source(master_path):
    global _MASTER_SIGNATURE
    prefix = __package__.rsplit('.', 1)[0] + '.' if '.' in __package__ else ''
    helper = importlib.import_module(prefix + 'Frida.helper')
    path = Path(master_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f'计算防守面板需要 master.db：{path}')
    stat = path.stat()
    signature = (str(path), stat.st_mtime_ns, stat.st_size)
    if _MASTER_SIGNATURE != signature or helper.MASTER is None or helper.MASTER.path.resolve() != path:
        helper.MASTER = None
        _MASTER_SIGNATURE = None
        helper.load_master_data(path)
        _MASTER_SIGNATURE = signature
    return helper


def _save_units(conn, defence_id, cuid, teams, own_camp):
    conn.execute('DELETE FROM gvg_defence_units WHERE defence_id=?', (defence_id,))
    for team, key in enumerate(('FirstTeam', 'SecondTeam'), 1):
        positions = (teams.get(key) or {}).get('PositionRoleMap') or {}
        if len(positions) > 3:
            raise ValueError('每半场防守角色不能超过三人')
        for pos, role in positions.items():
            bond = role.get('ArtifactData') or {}
            skills = [[s.get('StaticID'), s.get('Level')]
                      for s in (role.get('Skills') or {}).get('Skills') or []]
            equipment = role.get('EquipmentMap') or {}
            ids = []
            for part in PARTS:
                item = equipment.get(part) or {}
                ids.append(_save_equip(conn, _equipment_row(item, cuid, part, trusted=own_camp)))
            conn.execute("""
                INSERT INTO gvg_defence_units (
                    defence_id, team, pos, role_id, lv, star, awaken_lv, imprint_lv,
                    is_self_imprint, artifact_id, artifact_lv, skills,
                    weapon_id, head_id, body_id, necklace_id, ring_id, shoes_id
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (defence_id, team, int(pos), role['StaticID'], role.get('LV', role.get('Level')),
                  role.get('Star'), role.get('AwakenLV'), role.get('ImprintLV'),
                  role.get('IsSelfImprint'), bond.get('StaticID'), bond.get('LV'),
                  json.dumps(skills, separators=(',', ':')), *ids))


def _save_player(conn, account, match_id, date, guild, enemy, player, own_camp):
    info = player['PlayerInfo']
    cuid = int(info['CUID'])
    gid = guild['id']
    previous = conn.execute("""
        SELECT max_speed FROM gvg_defence
        WHERE account=? AND guild_id=? AND cuid=? AND max_speed IS NOT NULL
        ORDER BY match_date DESC, id DESC LIMIT 1
    """, (account, gid, cuid)).fetchone()
    conn.execute("""
        INSERT INTO gvg_defence (
            account, match_id, match_date, guild_id, guild_name, enemy_id, enemy_name,
            own_camp, cuid, name, avatar_role_id, max_speed
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(account,guild_id,match_id,own_camp,cuid) DO UPDATE SET
            guild_name=excluded.guild_name, enemy_id=excluded.enemy_id,
            enemy_name=excluded.enemy_name, name=excluded.name,
            avatar_role_id=excluded.avatar_role_id
    """, (account, match_id, date, gid, guild.get('name'), enemy.get('id'), enemy.get('name'),
          own_camp, cuid, str(info.get('Name') or cuid), info.get('LeaderSID'),
          previous[0] if previous else None))
    if 'DefenceTeamData' in player or 'DefenceRoles' in player:
        defence_id = conn.execute("""
            SELECT id FROM gvg_defence
            WHERE account=? AND guild_id=? AND match_id=? AND own_camp=? AND cuid=?
        """, (account, gid, match_id, own_camp, cuid)).fetchone()[0]
        if 'DefenceTeamData' in player:
            _save_units(conn, defence_id, cuid, player['DefenceTeamData'], own_camp)
        else:
            conn.execute('DELETE FROM gvg_defence_units WHERE defence_id=?', (defence_id,))
            conn.executemany("""
                INSERT INTO gvg_defence_units(defence_id,team,pos,role_id,skills)
                VALUES (?,?,?,?,'[]')
            """, ((defence_id, *role) for role in player['DefenceRoles']))


def match_scope(conn, route):
    account, target = route
    if target == 'self':
        condition = 'account=? AND EXISTS (SELECT 1 FROM gvg_defence_units u WHERE u.defence_id=d.id)'
        args = (account,)
    else:
        condition = "account='' AND guild_id=? AND own_camp=0"
        args = (target,)
    row = conn.execute(f"""
        SELECT guild_id, match_id, own_camp, account FROM gvg_defence d
        WHERE {condition}
        ORDER BY match_date DESC, id DESC LIMIT 1
    """, args).fetchone()
    return tuple(row) if row else (target, None, 0, account if target == 'self' else '')


def save_defence_match(route, match_id, guild, enemy, players, db_path=DATA_DB_PATH,
                       *, own_camp=False):
    account, target = route
    # Target rosters and manual notes are shared by GID across collecting accounts.
    owner = account if target == 'self' else ''
    gid = (guild.get('id') or '') if target == 'self' else target
    date = today()
    if not players:
        return
    match_id = match_id or date
    conn = connect_data(db_path)
    try:
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            for player in players:
                _save_player(conn, owner, match_id, date, {**guild, 'id': gid}, enemy, player, own_camp)
    finally:
        conn.close()


def _rebuild_role(unit, equips):
    role = dict(StaticID=unit['role_id'], LV=unit['lv'], Star=unit['star'],
                AwakenLV=unit['awaken_lv'], ImprintLV=unit['imprint_lv'],
                IsSelfImprint=unit['is_self_imprint'],
                ArtifactData=dict(StaticID=unit['artifact_id'], LV=unit['artifact_lv']),
                Skills={'Skills': [dict(StaticID=sid, Level=level)
                                   for sid, level in json.loads(unit['skills'])]},
                EquipmentMap={})
    marks = []
    for part in PARTS:
        equip = equips.get(unit[part.lower() + '_id'])
        detailed = equip is not None and equip['detail_lv'] == equip['lv']
        marks.append('o' if detailed else 'x')
        if equip is None:
            continue
        role['EquipmentMap'][part] = {
            'Set': equip['set_name'],
            'MainProp': {'PropertyType': equip['main_prop'], 'SValue': equip['main_value']},
            'SubProps': {'SourceValues': [
                {'PropertyType': kind, 'Value': value} for kind, value in _substats(equip).items()
                if kind in HP_PROPS or detailed
            ]},
        }
    return role, ''.join(marks)


def defence_panels(conn, player, master_path=MASTER_DB_PATH):
    units = conn.execute('SELECT * FROM gvg_defence_units WHERE defence_id=? '
                         'ORDER BY team, pos', (player['id'],)).fetchall()
    ids = {u[p.lower() + '_id'] for u in units for p in PARTS} - {None}
    equips = {}
    if ids:
        sql = 'SELECT * FROM gvg_equips WHERE equip_id IN (' + ','.join('?' for _ in ids) + ')'
        equips = {row['equip_id']: row for row in conn.execute(sql, tuple(ids))}
    output = {1: [], 2: []}
    with _STATS_LOCK:
        helper = _stats_source(master_path)
        for team in output:
            group = [u for u in units if u['team'] == team]
            if not group:
                continue
            rebuilt = [_rebuild_role(u, equips) for u in group]
            panels = helper.calculate_team_stats([role for role, _ in rebuilt])
            for unit, (role, marks), panel in zip(group, rebuilt, panels):
                row = dict(unit)
                gear = role['EquipmentMap']
                counts = Counter(e['Set'] for e in gear.values() if e['Set'])
                active = []
                for key, count in counts.most_common():
                    need = int((helper.MASTER.equipment_sets.get(key) or {}).get('Count') or 99)
                    active.extend([key] * (count // max(1, need)))
                row['sets'] = ','.join(active)
                row.update(equip_marks=marks, speed=round(panel['Speed']), hp=round(panel['HP']),
                           defence=round(panel['Defence']),
                           effect_hit_pct=round(panel['EffectHitRate'] * 100),
                           resistance_pct=round(panel['ResistanceRate'] * 100))
                output[team].append(row)
    return output
