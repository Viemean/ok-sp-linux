"""通过本地 HeSDK 登录态直连官方接口导入破幕记录；不占游戏窗口，可与任务并行。"""
from src.gacha import PROBLEMS, GachaError
from src.gacha import he_sdk
from src.gacha.importer import Result
from src.gacha.stats import POOLS

PATH_CACHE_NAME = 'session_path.json'


def _to_pulls(rows):
    """官方接口从新到旧返回；反转为从旧到新，保留同秒十连原始顺序。"""
    return [
        {
            'pool': str(row['pool_id']),
            'name': row['item_name'],
            'time': row['date'],
            'star': he_sdk.LEVEL_RARITY[row['level']],
            'up': bool(he_sdk.LEVEL_IS_UP[row['level']]),
        }
        for row in reversed(rows)
    ]


def _is_auth_error(message):
    lower = message.lower()
    return '登录态' in message or 'ticket' in lower or '重新打开游戏' in message or '先打开游戏' in message


def run(store, progress, stop):
    cache_path = store.folder / PATH_CACHE_NAME
    try:
        session = he_sdk.load_session(cache_path=cache_path)
    except he_sdk.SessionError as exc:
        return Result(problem=('无法读取登录态', str(exc)))
    except Exception:
        return Result(problem=('无法读取登录态', he_sdk.OPEN_GAME_MESSAGE))

    uid = session.role_id
    result = Result(uid=uid)
    errors = []

    for index, pool in enumerate(POOLS):
        if stop.is_set():
            result.problem = PROBLEMS['stopped']
            return result
        if index > 0:
            try:
                he_sdk._sleep(he_sdk._POOL_INTERVAL_SEC, stop)
            except he_sdk.FetchCancelled:
                result.problem = PROBLEMS['stopped']
                return result
        progress(pool, 1, 0)
        try:
            rows = he_sdk.fetch_pool(
                session,
                pool.id,
                on_page=lambda page, count, p=pool: progress(p, page, count),
                stop=stop,
            )
        except he_sdk.FetchCancelled:
            result.problem = PROBLEMS['stopped']
            return result
        except he_sdk.SessionError as exc:
            message = str(exc)
            errors.append(f'{pool.name}：{message}')
            if _is_auth_error(message):
                break
            continue
        except Exception:
            errors.append(f'{pool.name}：拉取失败，请稍后重试。')
            continue

        result.read[pool.id] = len(rows)
        if not rows:
            continue
        try:
            result.added[pool.id] = store.add(uid, _to_pulls(rows))
        except GachaError as exc:
            result.problem = exc.problem
            return result

    if errors and not result.read:
        result.problem = ('导入失败', '；'.join(errors))
    elif errors:
        result.problem = ('部分卡池未更新', '；'.join(errors))
    elif not any(result.read.values()):
        result.problem = PROBLEMS['empty']
    return result
