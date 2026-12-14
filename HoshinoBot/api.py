import json
import random
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import requests


BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / 'data'
ACCOUNT_PATH = DATA_DIR / 'account.json'

GAME_URL = 'https://game-arkre-labs.ecchi.xxx/Router/RouterHandler.ashx'
TOKEN_URL = 'https://sadpki-portal-v2.ebuajk.com/api/v2/token/access'
GAME_HEADERS = {
    'Content-Type': 'application/octet-stream',
    'User-Agent': (
        'UnityPlayer/2022.3.62f2 '
        '(UnityWebRequest/1.0, libcurl/8.10.1-DEV)'
    ),
}

requests.packages.urllib3.disable_warnings()

class ConfigError(RuntimeError):
    pass


class GameRequestError(RuntimeError):
    pass


def oid(value):
    if isinstance(value, dict):
        return str(value.get('$oid') or value.get('$id') or '')
    return str(value or '')


_ACCOUNT_FILE_LOCK = threading.Lock()


def _read_account_file(path):
    path = Path(path)
    if not path.is_file():
        raise ConfigError(
            '找不到 {}，请复制 account_example.json 后填写。'.format(path.name))
    try:
        with path.open('r', encoding='utf-8') as file:
            config = json.load(file)
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError('account.json 读取失败：{}'.format(exc)) from exc
    if not isinstance(config, dict):
        raise ConfigError('account.json 顶层必须是 JSON 对象')
    return config


SELF_GUILD = 'self'


def _accounts(config):
    rows = config.get('Accounts')
    if not isinstance(rows, list) or not rows:
        raise ConfigError('Accounts 必须是非空列表')
    accounts = {}
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise ConfigError(f'Accounts 第 {index} 项必须是对象')
        cuid = str(row.get('CUID', ''))
        if not cuid:
            # Temporary key for credential refresh before the first successful login.
            cuid = f'账号#{index}'
        elif not cuid.isascii() or not cuid.isdecimal() or cuid.startswith('0') or cuid in accounts:
            raise ConfigError('CUID 可留空，填写时必须是唯一的正整数')
        groups = row.get('GroupIDs', {})
        if not isinstance(groups, dict):
            raise ConfigError(f'{cuid} 的 GroupIDs 必须是群号到 self 或公会 GID 的字典')
        for group, target in groups.items():
            if not group.isdecimal() or str(int(group)) != group or int(group) <= 0:
                raise ConfigError(f'群号 {group} 无效')
            if not isinstance(target, str) or not target.strip() or target != target.strip():
                raise ConfigError(f'群 {group} 缺少有效的 self 或公会 GID')
        accounts[cuid] = row
    return accounts


def list_accounts(path=ACCOUNT_PATH):
    with _ACCOUNT_FILE_LOCK:
        return _accounts(_read_account_file(path))


def update_accounts(path=ACCOUNT_PATH):
    with _ACCOUNT_FILE_LOCK:
        config = _read_account_file(path)
    accounts = _accounts(config)
    pool = config.get('QueryGuildWarRank', [])
    if not isinstance(pool, list):
        raise ConfigError('QueryGuildWarRank 必须是列表')
    pool = [str(value) for value in pool if value != '']
    if any(not cuid.isdecimal() or cuid not in accounts for cuid in pool):
        raise ConfigError('QueryGuildWarRank 必须是 Accounts 中已配置的 CUID 列表')
    return accounts, list(dict.fromkeys(pool))


def load_config(path=ACCOUNT_PATH, *, account):
    with _ACCOUNT_FILE_LOCK:
        config = _read_account_file(path)
    selected = _accounts(config).get(str(account))
    if selected is None:
        raise ConfigError(f'未知账号：{account}')
    for field in ('Token', 'DeviceID'):
        if not str(selected.get(field) or '').strip():
            raise ConfigError(f'{account} 缺少 {field}')
    templates = config.get('EquipTemplates', [])
    if not isinstance(templates, list):
        raise ConfigError('顶层 EquipTemplates 必须是列表')
    return {**selected, 'EquipTemplates': templates}


def group_accounts(group_id, path=ACCOUNT_PATH, *, include_pending=False):
    routes = []
    for cuid, row in list_accounts(path).items():
        target = row.get('GroupIDs', {}).get(str(group_id))
        if target is not None and (include_pending or cuid.isdecimal()):
            routes.append((cuid, target))
    return routes


def save_token(token, path=ACCOUNT_PATH, *, account, previous=None):
    """Merge only the refreshed credential; never overwrite the other account."""
    path = Path(path)
    with _ACCOUNT_FILE_LOCK:
        config = _read_account_file(path)
        selected = _accounts(config).get(str(account))
        if selected is None:
            raise ConfigError(f'未找到账号 {account}，无法保存 Token')
        if previous is not None and selected.get('Token') != previous:
            raise ConfigError('账号配置已变化，无法保存 Token')
        selected['Token'] = token
        _write_accounts(path, config)


def _write_accounts(path, config):
    temp_path = path.with_suffix(path.suffix + '.tmp')
    with temp_path.open('w', encoding='utf-8') as file:
        json.dump(config, file, ensure_ascii=False, indent=2)
    temp_path.replace(path)


class GameClient:
    def __init__(self, config, account_path=ACCOUNT_PATH, session=None, *, account=None):
        self.account = str(account if account is not None else config['CUID'])
        self.config = config
        self.account_path = Path(account_path)
        self.http = session or requests.Session()
        self.aid = None
        self.session_id = None
        self.cuid = None
        self.login_data = None
        self._request_lock = threading.RLock()
        self._request_deadline = None

    @contextmanager
    def request_deadline(self, timestamp):
        """Temporarily bound requests, including automatic login retries."""
        with self._request_lock:
            previous = self._request_deadline
            self._request_deadline = timestamp
            try:
                yield
            finally:
                self._request_deadline = previous

    def _request_timeout(self, timeout=60):
        if self._request_deadline is None:
            return timeout
        remaining = self._request_deadline - time.time()
        if remaining <= 2:
            raise GameRequestError('Request deadline reached')
        return min(timeout, remaining - 1)

    def _post(self, url, payload=None, headers=None, timeout=60):
        timeout = self._request_timeout(timeout)
        response = self.http.post(
            url,
            json=payload,
            headers=headers or GAME_HEADERS,
            verify=False,
            timeout=timeout,
        )
        response.raise_for_status()
        response.encoding = 'utf-8'
        data = response.json()
        self._check_response(data)
        return data

    @staticmethod
    def _check_response(data):
        if not isinstance(data, dict):
            raise GameRequestError('服务器返回的不是 JSON 对象')
        error = data.get('Error') or data.get('error')
        error_code = data.get('ErrorCode')
        code = data.get('Code', data.get('code'))
        bad_code = code not in (None, 0, '0', 200, '200', 'Success', 'success')
        if data.get('Success') is False or error \
                or error_code not in (None, 0, '0', '') or bad_code:
            message = data.get('Message') or data.get('message')
            raise GameRequestError(str(message or error or error_code or code))

    def _send_route(self, route, data, delay=None):
        if delay:
            time.sleep(random.uniform(*delay))
        return self._post(GAME_URL, {'route': route, 'data': data})

    def _login_once(self):
        device_id = self.config.get('DeviceID')
        if not str(device_id or '').strip():
            raise ConfigError('新版 SDK 登录缺少 DeviceID，请填写获取 refreshToken 时的设备 ID')

        bulletin = query_bulletin(
            self.http, timeout=self._request_timeout())
        info = bulletin.get('Info') or {}
        versions = info.get('AvailableVersions') or []
        if not versions:
            raise GameRequestError('公告响应缺少 AvailableVersions')

        # Token stores the SDK refreshToken; use the returned accessToken to log in.
        headers = dict(GAME_HEADERS)
        headers['Authorization'] = 'Bearer {}'.format(self.config['Token'])
        headers['DeviceId'] = device_id
        token_result = self._post(TOKEN_URL, headers=headers, timeout=60)
        token_payload = token_result.get('data')
        if not isinstance(token_payload, dict) or not all(
                token_payload.get(field)
                for field in ('userId', 'accessToken', 'refreshToken')):
            raise GameRequestError('刷新 Token 的响应字段不完整')
        login_id = token_payload['userId']
        login_token = token_payload['accessToken']
        refresh_token = token_payload['refreshToken']
        save_token(refresh_token, self.account_path, account=self.account, previous=self.config['Token'])
        self.config['Token'] = refresh_token

        result = self._send_route('AccountHandler.Login', {
            'LoginID': login_id,
            'Token': login_token,
            'Version': versions[-1],
            'LoginType': 'Erolabs',
            'IsNewSDK': True,
            'DeviceID': device_id,
        })
        account_info = result.get('Info') or {}
        self.aid = oid(account_info.get('_id'))
        self.session_id = result.get('SessionID')
        self.cuid = account_info.get('CUID')
        if not self.aid or not self.session_id or self.cuid is None:
            raise GameRequestError('登录响应缺少 AID、SessionID 或 CUID')
        if str(self.cuid) != self.account:
            self._sync_cuid()
        self.login_data = result
        return result

    def _sync_cuid(self):
        old, new = self.account, str(self.cuid)
        if not new.isascii() or not new.isdecimal() or new.startswith('0'):
            raise GameRequestError('登录返回的 CUID 无效')
        with _SHARED_CLIENT_LOCK, _ACCOUNT_FILE_LOCK:
            config = _read_account_file(self.account_path)
            accounts = _accounts(config)
            row = accounts.get(old)
            if not row or row.get('Token') != self.config['Token']:
                raise ConfigError('账号配置已变化，无法更新 CUID')
            if new in accounts:
                raise ConfigError(f'登录返回的 CUID {new} 已属于另一条账号配置')
            row['CUID'] = new
            if old.isdecimal() and 'QueryGuildWarRank' in config:
                config['QueryGuildWarRank'] = [
                    new if str(value) == old else value for value in config['QueryGuildWarRank']
                ]
            _write_accounts(self.account_path, config)
            self.config['CUID'] = new
            self.account = new
            if _SHARED_CLIENTS.get(old) is self:
                _SHARED_CLIENTS[new] = _SHARED_CLIENTS.pop(old)

    def login(self, attempts=3, force=False):
        with self._request_lock:
            if self.session_id and not force:
                return None
            last_error = None
            for attempt in range(1, attempts + 1):
                self._request_timeout()
                try:
                    return self._login_once()
                except Exception as exc:
                    last_error = exc
                    self.aid = self.session_id = self.cuid = None
                    self.login_data = None
                    if attempt < attempts:
                        time.sleep(attempt)
            raise GameRequestError('连续登录 {} 次失败：{}'.format(
                attempts, last_error)) from last_error

    def call(self, route, data=None, attempts=3, delay=None,
             required_key=None, login_attempts=3, on_first_result=None):
        with self._request_lock:
            last_error = None
            for attempt in range(1, attempts + 1):
                self._request_timeout()
                try:
                    if not self.session_id:
                        self.login(attempts=login_attempts)
                    result = self.call_once(
                        route, data, delay=delay, required_key=required_key)
                except Exception as exc:
                    last_error = exc
                    self.aid = self.session_id = self.cuid = None
                    self.login_data = None
                    if attempt == 1 and on_first_result:
                        on_first_result(None, exc)
                    if attempt < attempts:
                        self.login(attempts=login_attempts)
                else:
                    if attempt == 1 and on_first_result:
                        on_first_result(result, None)
                    return result
            raise GameRequestError(
                '{} 连续请求 {} 次失败：{}'.format(
                    route, attempts, last_error)
            ) from last_error

    def call_once(self, route, data=None, delay=None, required_key=None):
        """Send one request without clearing or refreshing the session."""
        with self._request_lock:
            if not self.session_id:
                raise GameRequestError('当前没有有效登录会话')
            payload = dict(data or {})
            payload.update({'AID': self.aid, 'SessionID': self.session_id})
            result = self._send_route(route, payload, delay=delay)
            if required_key and required_key not in result:
                raise GameRequestError(
                    '{} 响应缺少 {}'.format(route, required_key))
            return result


def query_bulletin(session=None, timeout=60):
    """Fetch public patch/version metadata without a game login."""
    owns_session = session is None
    http = session or requests.Session()
    try:
        response = http.post(
            GAME_URL,
            json={
                'route': (
                    'GameServerDBSettingHandler.QueryBulletinInfoResult'),
                'data': {},
            },
            headers=GAME_HEADERS,
            verify=False,
            timeout=timeout,
        )
        response.raise_for_status()
        response.encoding = 'utf-8'
        data = response.json()
        GameClient._check_response(data)
        return data
    finally:
        if owns_session:
            http.close()


_SHARED_CLIENTS = {}
_SHARED_CLIENT_LOCK = threading.Lock()


def get_game_client(reload_config=False, *, account):
    """Independent sessions backed by the same account.json."""
    account = str(account)
    with _SHARED_CLIENT_LOCK:
        if reload_config or not account.isdecimal() or account not in _SHARED_CLIENTS:
            config = load_config(account=account)
            old_client = _SHARED_CLIENTS.get(account)
            if old_client is not None:
                old_client.http.close()
            _SHARED_CLIENTS[account] = GameClient(config, account=account)
        return _SHARED_CLIENTS[account]


def team_roles(team):
    return [role for _, role in sorted(
        (team.get('PositionRoleMap') or {}).items(), key=lambda pair: int(pair[0]))]


def query_guild(client, guild_id):
    return client.call(
        'GuildHandler.QueryPartialGuildDataForGuildWar',
        {'GuildID': guild_id},
        delay=(0.8, 1.2),
        required_key='GuildData',
    )


def query_top_guilds(client):
    rank_data = client.call(
        'GuildWarHandler.QueryNowGuildWarRank',
        {},
        delay=(0.8, 1.2),
        required_key='GuildWarCampaignInfoList',
    )
    ranked = rank_data.get('GuildWarCampaignInfoList') or []
    guilds = []
    seen_ids = set()
    for item in ranked[:20]:
        guild_id = oid((item.get('GuildSubInfo') or {}).get('_id'))
        if not guild_id or guild_id in seen_ids:
            continue
        seen_ids.add(guild_id)
        guilds.append(query_guild(client, guild_id))
    if not guilds:
        raise GameRequestError('团战排行榜前20名中没有可查询的佣兵团')
    return guilds


def query_member_logs(client, cuid):
    return client.call(
        'GuildWarHandler.QueryGuildWarBattleLogListByAccount',
        {'TargetCUID': int(cuid)},
        delay=(0.08, 0.12),
        required_key='SubLogs',
    )


def query_battle_detail(client, battle_id):
    return client.call_once(
        'GuildWarHandler.QueryGuildWarBattleLogByID',
        {'TargetCUID': int(client.cuid), 'TargetID': battle_id},
        delay=(0.8, 1.2),
        required_key='Logs',
    )
