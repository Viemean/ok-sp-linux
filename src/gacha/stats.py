"""抽卡统计：保底、出金、称号。规则移植自 SilverPalaceGachaStats 小程序（MIT，见 THIRD_PARTY.md），改规则时两边一起改。"""
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from math import floor, inf

from src.gacha.records import fragments


@dataclass(frozen=True)
class Pool:
    id: str
    name: str
    hard: int  # 最多多少抽保底：限定池指 UP，常驻和首演指五星
    rate: float = 0.  # 限定池含保底的 UP 综合概率（官方 2026-12-19 公开信）
    weapon: bool = False

    @property
    def limited(self):
        return self.rate > 0


ROLE, WEAPON = Pool('2001', '限定角色', 100, .014), Pool('3001', '限定武器', 80, .015, True)
FIRST = Pool('4001', '首演角色', 50)  # 一共只能抽 50 次
POOLS = (ROLE, WEAPON, Pool('1001', '常驻角色', 80), Pool('1002', '常驻武器', 80, weapon=True), FIRST)

# 称号看平均多少抽出一个 UP：0 是一抽就出，1 正好等于概率平均，2 是每次都吃满保底
TITLES = ((.25, '天选之子'), (.45, '终极欧皇'), (.62, '欧皇'), (.8, '小欧皇'), (.95, '运气不错'),
          (1.15, '平平无奇'), (1.35, '有点点背'), (1.6, '小非酋'), (1.85, '非酋'), (inf, '终极非酋'))


def pull_band(pool, pull_no):
    """某一次出货所在的官方概率区间：(文案, 是否进入递增/保底区间)。"""
    if pool is FIRST:
        return ('首演保底 1–50', False)
    if pool.id == '2001':
        if pull_no >= 100:
            return ('保底 100 · 必出当期 UP', True)
        if pull_no >= 66:
            return ('递增区间 66–99 · UP 0.4%→30%', True)
        return ('基础区间 1–65 · UP 0.4%', False)
    if pool.id == '3001':
        if pull_no >= 80:
            return ('保底 80 · 必出当期 UP', True)
        if pull_no >= 66:
            return ('递增区间 66–79 · UP 0.4%→14.4%', True)
        return ('基础区间 1–65 · UP 0.4%', False)
    if pull_no >= 80:
        return ('保底 80 · 必出 5★', True)
    if pull_no >= 66:
        return ('递增区间 66–79 · 5★ 0.8%→35.8%', True)
    return ('基础区间 1–65 · 5★ 0.8%', False)


@dataclass
class Gold:
    """一个五星。"""
    pool: Pool
    name: str
    time: str
    pulls: int  # 距上一个五星多少抽
    up: bool
    off: bool  # 歪了
    full: bool  # 超级保底：从上一个 UP 起正好抽满
    cycle: list = field(default_factory=list)  # 超级保底是由哪几个五星凑满的：[(名字, 抽数, 是否歪)]
    pity: int = 0  # 累计保底抽数：限定池歪了不重置
    star: int = 5
    index: int = 0  # 在原始从旧到新序列里的位置
    least: bool = False  # 前面有没读到的，抽数只多不少

    @property
    def count(self):
        return f'{self.pulls}{"+"*self.least}'

    @property
    def shown_pulls(self):
        return self.pity or self.pulls

    @property
    def band(self):
        return pull_band(self.pool, self.shown_pulls)

    @property
    def tone(self):
        return tone(self.pulls, self.pool.hard)

    @property
    def pity_tone(self):
        return tone(self.shown_pulls, self.pool.hard)


@dataclass
class Four:
    """一个四星（角色或武器）。"""
    pool: Pool
    name: str
    time: str
    up: bool
    star: int = 4
    index: int = 0
    pulls: int = 0  # 距上一个四星或五星多少抽（10 抽保底）


@dataclass
class PoolStats:
    pool: Pool
    total: int
    golds: list  # 从新到旧
    pity: int  # 现在垫了多少；限定池歪了不清零
    since: int  # 距上次五星多少抽
    ups: int
    whole: int = 0  # 其中从头到尾都读到的 UP 有几个，一共用了多少抽。没读全时，缺口后面的第一个不算
    spent: int = 0
    gap: dict | None = None  # 没读全时差在哪，见 sheets.Reading
    least: bool = False  # 垫了多少是从缺口数起的，只多不少
    staged: int = 0
    aside: int = 0  # 接不上的有几段，单独存着，不计入统计
    fours: list = field(default_factory=list)  # 四星记录，从新到旧
    pity4: int = 0  # 距上次四星或五星多少抽

    @property
    def ended(self):
        return self.pool is FIRST and self.total >= self.pool.hard

    @property
    def average(self):
        known = [gold.pulls for gold in self.golds if not gold.least]  # 正在垫的不算
        return sum(known)/len(known) if known else None

    @property
    def per_up(self):
        return self.spent/self.whole if self.whole else None

    @property
    def status(self):
        if self.aside:
            return f'没读全，暂存 {self.staged} 条'
        if self.gap:
            return f'没读全，{missing(self.gap)}'
        if self.ended:
            return '首演已抽满'
        if not self.total:
            return '还没有这个卡池的记录'
        left = self.pool.hard-self.pity
        return f'{"UP 保底" if self.pool.limited else "五星保底"}最多还差 {left} 抽' if left > 0 else '已超保底，请核对记录'

    @property
    def rate_band(self):
        """当前垫抽所处的官方概率区间：(文案, 是否进入递增/保底区间)。"""
        if self.pool is FIRST:
            return ('', False) if self.ended else ('50 抽内必得 5★', False)
        return pull_band(self.pool, self.pity+1)


@dataclass
class Summary:
    total: int
    pools: list
    golds: list  # 所有卡池的五星，从新到旧
    title: str
    note: str
    scores: list  # [(数值, 单位, 名称)]
    fours: list = field(default_factory=list)  # 所有卡池的四星，从新到旧


def tone(pulls, hard):
    """条的颜色按这个池自己的保底算：一半以内绿，八成以内黄，再往上红，吃满深红。"""
    share = pulls/hard
    return 'low' if share <= .5 else 'mid' if share < .8 else 'high' if share < 1 else 'full'


def missing(gap):
    """还差 31 到 35 条。"""
    if not gap['cut']:
        return f'可能少 {gap["most"]} 条' if gap['most'] else '条数对不上'
    return f'还差 {gap["least"]} 到 {gap["most"]} 条' if gap['most'] else '还差几条不确定'


def summarize(pulls, partial=None):
    """pulls 从旧到新：{pool, name, time, star, up}。partial 是没读全的卡池，见 records.Store.partial，接在后面一起算。"""
    partial = partial or {}
    pools = [_pool(pool, [pull for pull in pulls if pull['pool'] == pool.id], partial.get(pool.id)) for pool in POOLS]
    golds = sorted((gold for stats in pools for gold in stats.golds), key=lambda gold: (gold.time, gold.index), reverse=True)
    fours = sorted((four for stats in pools for four in stats.fours), key=lambda four: (four.time, four.index), reverse=True)
    role, weapon = pools[:2]
    got = len(role.golds)+len(weapon.golds)
    share = f'{floor(100*(role.ups+weapon.ups)/got+.5)}%' if got else '—'
    title, note = _luck([role, weapon])
    half = [stats.pool.name for stats in pools if stats.gap]
    if half:
        names = '、'.join(half) if len(half) <= 2 else f'{len(half)} 个卡池'
        note = f'{names}没读全，'+('分开存的暂不算' if any(stats.aside for stats in pools) else '先按读到的算')
    total = sum(stats.total for stats in pools)
    return Summary(total, pools, golds, title, note,
                   [(str(total), '', '总抽数'), (share, '', '限定池 UP 占比'), (str(len(golds)), '', '五星数'),
                    (short(role.per_up), '抽', '平均每个 UP 角色'), (short(weapon.per_up), '抽', '平均每把 UP 武器')],
                   fours)


def short(number):
    """一位小数，末尾的 0 不写；没有就是一条横线。"""
    if number is None:
        return '—'
    return str(Decimal(number).quantize(Decimal('.1'), ROUND_HALF_UP)).removesuffix('.0')


def _pool(pool, pulls, part=None):
    golds, fours, cycle, since, since4, pity, ups, whole, spent, least, unsure = [], [], [], 0, 0, 0, 0, 0, 0, False, False
    rows, gap, staged, aside = pulls, None, 0, 0
    if part:
        gap, pieces = part['gap'], fragments(part)
        staged = sum(len(piece['pulls']) for piece in pieces)
        if len(pieces) > 1 or staged and pulls and part['pulls'][0]['time'] <= pulls[-1]['time']:
            aside = len(pieces)
        else:
            rows = pulls+part['pulls']
    for at, pull in enumerate(rows):
        if gap and gap['cut'] and at == len(pulls):  # 这里缺了几条：从头数，下一个五星、下一个 UP 用的抽数只多不少
            since, since4, pity, cycle, least, unsure = 0, 0, 0, [], True, True
        since, since4, pity = since+1, since4+1, pity+1
        if pull['star'] == 4:
            fours.append(Four(pool, pull['name'], pull['time'], bool(pool.limited and pull['up']), index=at, pulls=since4))
            since4 = 0
            continue
        if pull['star'] != 5:
            continue
        up = pool.limited and pull['up']
        off = pool.limited and not up
        full = up and pity == pool.hard and not unsure
        cycle.append((pull['name'], since, off))
        golds.append(Gold(pool, pull['name'], pull['time'], since, up, off, full, cycle if full else [],
                          pity, index=at, least=least))
        since = since4 = 0
        least = False
        if not off:
            if up and not unsure:
                whole, spent = whole+1, spent+pity
            ups, pity, cycle, unsure = ups+up, 0, [], False
    return PoolStats(pool, len(rows), golds[::-1], pity, since, ups, whole, spent, gap, unsure, staged, aside,
                     fours[::-1], since4)


def _luck(limited):
    got = sum(stats.whole for stats in limited)
    if not got:
        return '等待 UP', '限定池还没出过 UP'
    spent = sum(stats.spent for stats in limited)  # 正在垫的不算
    mean = sum(stats.whole/stats.pool.rate for stats in limited)
    worst = sum(stats.whole*stats.pool.hard for stats in limited)
    at = spent/mean if spent <= mean else 1+(spent-mean)/(worst-mean)
    title = next(name for top, name in TITLES if at <= top)
    if got < 5:
        return title, f'限定池才 {got} 个 UP，称号先看个乐'
    return title, f'{got} 个 UP 花了 {spent} 抽，按概率平均要 {floor(mean+.5)} 抽'
