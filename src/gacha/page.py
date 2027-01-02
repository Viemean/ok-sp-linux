"""「抽卡总结」页：一键导入游戏里的破幕记录，看总览、保底和每个五星。导入由任务去做，页面在后台线程里等，不会卡。"""
import sys
import threading
import time

from PySide6.QtCore import QPoint, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QBoxLayout, QFrame, QGridLayout, QHBoxLayout, QLineEdit, QScrollArea, QVBoxLayout, QWidget

from ok.ui.qt.kit import Button, Card, ComboBox, Label, TabStrip, confirm, show_toast
from ok.ui.qt.kit.dialogs import Dialog
from ok.ui.qt.kit.icons import icon
from ok.ui.qt.kit.theme import theme
from src.gacha import PROBLEMS, TITLE, GachaError
from src.gacha.board import GAP, GOLD, LINE, Banner, Hero, Pools, Records, Steps
from src.gacha.importer import Result, run
from src.gacha.mobile_dialog import MobileDialog, start_export
from src.gacha.poster import Share
from src.gacha.records import Store, fragments
from src.gacha.stats import POOLS, short, summarize

SIDE = 288  # 左边卡池列表的宽度
CRYSTALS = 160  # 一抽的水晶


def _default_importer():
    if sys.platform != 'win32':
        from src.gacha.sdk_importer import run as sdk_run
        return sdk_run
    return run


class AccountDialog(Dialog):
    def __init__(self, page):
        super().__init__(page, '添加或切换账号', '输入已有 UID 可直接切换。新账号暂时没有记录，导入时按游戏当前登录的 UID 保存。',
                         ok_text='添加或切换', cancel_text='取消')
        self.store = page.store
        self.entry = QLineEdit()
        self.entry.setPlaceholderText('游戏 UID（1 到 24 位数字）')
        self.entry.setAccessibleName('游戏 UID')
        self.feedback = Label('', 'secondary', word_wrap=True)
        self.body.addWidget(self.entry)
        self.body.addWidget(self.feedback)

    def validate(self):
        try:
            self.uid = self.store.ensure_account(self.entry.text())
        except GachaError as error:
            self.feedback.setText('无法创建账号，请检查磁盘空间和文件夹权限。' if error.kind == 'disk'
                                  else '。'.join(error.problem))
            self.entry.setFocus()
            return False
        return True


class GachaPage(QWidget):
    progress = Signal(object, int, int)  # 卡池、第几页、已读几条
    finished = Signal(object)

    def __init__(self, store=None, importer=None, parent=None):
        super().__init__(parent)
        self.setObjectName('ok_sp_gacha')
        self.store, self._import = store or Store(), importer or _default_importer()
        self.uid, self._stop = '', None  # _stop 有值就是正在导入
        self.mobile_dialog = self._exporting = None
        self._record_count = 0
        self._build()
        self.progress.connect(self._show_progress)
        self.finished.connect(self._done)
        theme.install(self)
        theme.changed.connect(self._refresh_icons)
        self._refresh_icons()
        self.reload()

    # 搭页面 --------------------------------------------------------------
    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.scroll = QScrollArea()
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        outer.addWidget(self.scroll)
        self.content = QWidget()
        self.content.setObjectName('scrollContents')
        self.scroll.setWidget(self.content)
        page = QVBoxLayout(self.content)
        page.setContentsMargins(28, 20, 28, 28)
        page.setSpacing(GAP)
        page.addLayout(self._header())
        page.addWidget(self._notice_card())
        self.hero = Hero()
        self.hero.clicked.connect(self._explain)
        page.addWidget(self.hero)
        page.addWidget(self._rules_card())
        page.addWidget(self._body())
        page.addWidget(self._empty(), 1)
        page.addStretch(0)
        self.scroll.verticalScrollBar().valueChanged.connect(self._follow)

    def _header(self):
        self.when = Label('', 'secondary')
        self.when.setMinimumWidth(1)  # 日期写得长时不把整页撑宽
        self.account = ComboBox()
        self.account.setMinimumWidth(150)
        self.account.currentTextChanged.connect(self._switch_account)
        self.add_account = Button('', 'plus', 'subtle')
        self.add_account.setToolTip('添加或切换账号')
        self.add_account.clicked.connect(self._add_account)
        self.folder = Button('', 'folder', 'subtle')
        self.folder.setToolTip('打开存放记录的文件夹')
        self.folder.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.store.folder.resolve()))))
        self.remove = Button('', 'trash', 'subtle')
        self.remove.setToolTip('删除这个账号的记录')
        self.remove.clicked.connect(self._remove)
        self.share = Button('保存图片', 'image')
        self.share.setToolTip('把总览和限定池的五星存成一张图')
        self.share.clicked.connect(self._share)
        self.mobile = Button('手机查看', 'share')
        self.mobile.setToolTip('用微信小程序看保底、查出金、生成分享长图，也可备份到云端')
        self.mobile.pressed.connect(self._prepare_export)
        self.mobile.clicked.connect(self._mobile)
        self.button = Button()
        self.button.clicked.connect(self._press)
        words = QVBoxLayout()
        words.setSpacing(3)
        words.addWidget(Label(TITLE, 'title'))
        words.addWidget(self.when)
        self.head_line = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.head_line.setSpacing(8)
        self.head_line.addLayout(words, 1)
        self.tool_line = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.tool_line.setSpacing(8)
        self.tools = (self.account, self.add_account, self.folder, self.remove, self.share, self.mobile, self.button)
        split = self.tools.index(self.share)
        for group in (self.tools[:split], self.tools[split:]):
            row = QHBoxLayout()
            row.setSpacing(8)
            row.addStretch()
            for widget in group:
                row.addWidget(widget, 0, Qt.AlignmentFlag.AlignVCenter)
            self.tool_line.addLayout(row)
        self.head_line.addLayout(self.tool_line)
        self.steps = Steps()
        header = QVBoxLayout()
        header.setSpacing(8)
        header.addLayout(self.head_line)
        header.addWidget(self.steps)
        return header

    def _notice_card(self):
        self.notice = Card(look='inset')
        self.notice_icon, self.what, self.todo = Label(), Label('', 'strong'), Label('', 'secondary', word_wrap=True)
        row = QHBoxLayout(self.notice)
        row.setContentsMargins(16, 12, 16, 12)
        row.setSpacing(10)
        row.addWidget(self.notice_icon)
        row.addWidget(self.what)
        row.addWidget(self.todo, 1)
        self.notice.hide()
        return self.notice

    def _rules_card(self):
        """默认折叠的概率区间与保底说明。"""
        self.rules_card = Card(look='inset')
        box = QVBoxLayout(self.rules_card)
        box.setContentsMargins(14, 8, 14, 8)
        box.setSpacing(6)
        self.rules_toggle = Button('概率区间与保底规则 ▸', variant='subtle')
        self.rules_toggle.setStyleSheet('text-align: left; padding: 2px 4px;')
        self.rules_toggle.clicked.connect(self._toggle_rules)
        box.addWidget(self.rules_toggle, 0, Qt.AlignmentFlag.AlignLeft)
        self.rules_body = QWidget()
        lines = QVBoxLayout(self.rules_body)
        lines.setContentsMargins(6, 2, 6, 4)
        lines.setSpacing(4)
        for text in (
            '限时剧目（2001 / 2002，限定角色）：5★ 基础 0.80%（UP 0.40% + 常驻 0.40%），综合 5★ 1.63% / UP 1.40%；第 66 抽起 UP 概率递增至第 99 抽 30%；至多 100 抽必出当期 UP。',
            '限时独白（3001 / 3002，限定动机）：5★ 基础 0.80%（UP 0.40% + 常驻 0.40%），综合 5★ 1.75% / UP 1.50%；第 66 抽起 UP 概率递增至第 79 抽 14.4%；至多 80 抽必出当期 UP。',
            '固定剧目（1001，常驻角色）：5★ 基础 0.80%，综合 1.80%；第 66 抽起递增至第 79 抽 35.8%；至多 80 抽必得 5★；累计 200 抽「启幕自荐」自选 1 名（永久仅一次）。',
            '固定独白（1002，常驻动机）：5★ 基础 0.80%，综合 1.80%；第 66 抽起递增至第 79 抽 35.8%；至多 80 抽必得 5★。',
            '4★ / 3★：4★ 基础 6.00%，综合 12.00%，至多 10 抽必出 4★ 或以上（限定池 50% UP，至多 20 抽必出 UP 4★）；3★ 基础 93.20%。',
            '副产物兑换：12 思维碎片 = 1 抽（不限购）；60 思维沙砾 = 1 抽（各弹种每月限购 5 张，共 15 抽 / 月）。',
        ):
            lines.addWidget(Label(text, 'secondary', word_wrap=True))
        self.rules_body.hide()
        box.addWidget(self.rules_body)
        return self.rules_card

    def _toggle_rules(self):
        opened = not self.rules_body.isVisible()
        self.rules_body.setVisible(opened)
        self.rules_toggle.setText('概率区间与保底规则 ▾' if opened else '概率区间与保底规则 ▸')

    def _empty(self):
        """还没有记录时的大卡，照小程序首页：正中是说明和导入按钮。"""
        self.empty = Banner()
        self.empty.setMinimumHeight(330)
        self.empty.setMaximumHeight(400)
        self.empty_title, self.empty_text = Label('', 'display'), Label()
        self.empty_steps = Steps(color=GOLD, track=LINE)
        self.empty_button = Button()
        self.empty_button.clicked.connect(self._press)
        small = Label('白银之城')
        for label, look in ((small, 'color: #d6def5; font-size: 13px'), (self.empty_text, 'color: #d6def5'),
                            (self.empty_title, 'color: #ffffff; font-size: 30px')):
            label.setStyleSheet(look)
        column = QVBoxLayout(self.empty)
        column.setContentsMargins(36, 32, 36, 36)
        column.setSpacing(0)
        column.addStretch(1)
        for widget, gap in ((small, 6), (self.empty_title, 10), (self.empty_text, 22), (self.empty_steps, 22),
                            (self.empty_button, 0)):
            column.addWidget(widget, 0, Qt.AlignmentFlag.AlignHCenter)
            column.addSpacing(gap)
        column.addStretch(1)
        self.empty_steps.setFixedWidth(300)
        self.empty_text.setFixedSize(300, 42)  # 导入时只有一行字，位置也不变
        self.empty_text.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        return self.empty

    def _body(self):
        self.body = QWidget()
        self.pools, self.records = Pools(), Records()
        self.pools.picked.connect(self._pick)
        self.side = QWidget()  # 占住左边整列，里面的卡池列表跟着滚动
        self.pool_card = Card(self.side)
        inside = QVBoxLayout(self.pool_card)
        inside.setContentsMargins(8, 8, 8, 8)
        inside.addWidget(self.pools)
        self.rarity = TabStrip()
        self.rarity.add_tab('all', '全部')
        self.rarity.add_tab('5', '仅五星')
        self.rarity.add_tab('4', '仅四星')
        self.rarity.set_current('all')
        self.rarity.current_changed.connect(lambda key: self.records.fill(rarity=key))
        self.order = TabStrip()
        self.order.add_tab('pool', '按卡池')
        self.order.add_tab('time', '按时间')
        self.order.set_current('pool')
        self.order.current_changed.connect(lambda key: self.records.fill(by_time=key == 'time'))
        self.look = TabStrip()
        self.look.add_tab('list', '列表')
        self.look.add_tab('cards', '卡片')
        self.look.set_current('list')
        self.look.current_changed.connect(lambda key: self.records.fill(cards=key == 'cards'))
        head = QHBoxLayout()
        head.addWidget(Label('出货记录', 'subtitle'), 1)
        head.addWidget(self.rarity)
        head.addWidget(self.order)
        head.addWidget(self.look)
        right = QVBoxLayout()
        right.setSpacing(10)
        right.addLayout(head)
        right.addWidget(self.records)
        right.addStretch(1)
        self.body_line = QBoxLayout(QBoxLayout.Direction.LeftToRight, self.body)
        self.body_line.setContentsMargins(0, 0, 0, 0)
        self.body_line.setSpacing(18)
        self.body_line.addWidget(self.side)
        self.body_line.addLayout(right, 1)
        return self.body

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()

    def _fit(self):
        """按宽度换排法：窄的时候卡池列表排到上面，总数排到称号下面。"""
        width = self.width()-56
        across, down = QBoxLayout.Direction.LeftToRight, QBoxLayout.Direction.TopToBottom
        self.hero.fit(width)
        self.head_line.setDirection(across if width >= 780 else down)
        self.tool_line.setDirection(across if width >= 540 else down)
        self.share.setText('保存图片' if width >= 680 else '')  # 再窄就只留图标
        self.mobile.setText('手机查看' if width >= 760 else '')
        beside = width >= 760
        self.body_line.setDirection(across if beside else down)
        self.pools.set_columns(1 if beside else 3)
        high = self.pools.height()+16
        self.side.setFixedWidth(SIDE if beside else width)
        self.side.setMinimumHeight(high)
        self.side.setMaximumHeight(16777215 if beside else high)
        self.pool_card.resize(self.side.width(), high)
        self._follow()

    def _follow(self, *_):
        """往下看记录时，左边的卡池列表留在眼前。"""
        self.records.close_detail()
        room = self.side.height()-self.pool_card.height()
        passed = self.scroll.verticalScrollBar().value()-self.side.mapTo(self.content, QPoint()).y()+GAP
        fits = self.pool_card.height()+2*GAP < self.scroll.viewport().height()
        self.pool_card.move(0, max(0, min(room, passed)) if fits else 0)

    def _refresh_icons(self):
        self.notice_icon.setPixmap(icon('alert', theme.color('warning')).pixmap(18, 18))

    # 显示 ----------------------------------------------------------------
    def reload(self, uid=''):
        """从本机重新读。uid 是想看的账号，没有就留在当前账号，再没有就看最近导入的。"""
        accounts = self.store.accounts()
        previous = self.uid
        self.uid = next((one for one in (uid, self.uid) if one in accounts), accounts[0] if accounts else '')
        if self.uid != previous:
            self.pools.pick('')
        self.account.setToolTip(f'UID {self.uid} · 切换账号' if self.uid else '')
        self.account.blockSignals(True)
        self.account.clear()
        self.account.addItems(accounts)
        self.account.setCurrentText(self.uid)
        self.account.blockSignals(False)
        self._show()

    def _show(self):
        try:
            pulls, saved = self.store.load(self.uid) if self.uid else ([], 0)
            partial = self.store.partial(self.uid) if self.uid else {}
            self._record_count = len(pulls) + sum(len(p['pulls']) for part in partial.values() for p in fragments(part))
        except GachaError as error:
            pulls, saved, partial = [], 0, {}
            self._record_count = None
            self._tell(error.problem)
        self.saved = saved
        self.summary = summary = summarize(pulls, partial)
        some = bool(self.uid)
        for widget in (*self.tools, self.hero, self.body):
            widget.setVisible(some or widget in (self.add_account, self.mobile))
        self.empty.setVisible(not some)
        self.hero.fill(summary)
        self.pools.fill(summary)
        self.records.fill(summary)
        if self.mobile_dialog is not None:
            self.mobile_dialog.refresh()
        self._idle()

    def _idle(self):
        """不在导入时的文字和按钮。"""
        when = f'上次导入 {moment(self.saved)}' if self.saved else ''
        if self.uid and not self.saved and self._record_count == 0:
            when = '请在游戏中登录此账号后导入'
        self.when.setText(when)
        self.empty_title.setText('我的抽卡记录')
        self.empty_text.setText('打开游戏，点一下就能导入\n记录只存在这台电脑上' if sys.platform == 'win32'
                                else '登录过游戏即可导入，不占用任务窗口\n记录只存在这台电脑上')
        self._set_buttons('一键导入', 'download', 'primary')
        self.steps.set(-1)
        self.empty_steps.set(-1)

    def _set_buttons(self, text, sign, variant, usable=True):
        for button in (self.button, self.empty_button):
            button.setText(text)
            button.set_icon(sign)
            button.set_variant(variant)
            button.setEnabled(usable)
            button.setFixedWidth(116)  # 换字会清掉宽度，所以每次重设，旁边的东西才不挪位置

    def _tell(self, problem, extra=''):
        what, todo = problem
        self.what.setText(what)
        self.todo.setText(todo+extra)
        self.notice.show()

    def _pick(self, key):
        self.order.setVisible(not key)  # 只看一个卡池时本来就是按时间排的
        self.records.fill(only=key)
        bar = self.scroll.verticalScrollBar()
        bar.setValue(min(bar.value(), self.body.y()-GAP))

    def _explain(self):
        """点大卡：这些数怎么算的，每个卡池平均多少抽，一共折合多少水晶。"""
        summary = self.summary
        dialog = Dialog(self, summary.title, f'{summary.note}。限定池 UP 占比包含保底。平均每个 UP 的抽数计入歪掉的抽数，'
                        '不含当前未完成的保底。', cancel_text='关闭')
        table = QGridLayout()
        table.setHorizontalSpacing(28)
        table.setVerticalSpacing(10)
        table.setColumnStretch(0, 1)
        for line, stats in enumerate(summary.pools):
            each = f'每金 {short(stats.average)} 抽' if stats.golds else ''
            for column, label in enumerate((Label(stats.pool.name), Label(f'{stats.total} 抽', 'strong'),
                                            Label(each, 'secondary'))):
                table.addWidget(label, line, column, Qt.AlignmentFlag.AlignRight if column else Qt.AlignmentFlag.AlignLeft)
        dialog.body.addLayout(table)
        dialog.body.addWidget(Label(f'按每抽 {CRYSTALS} 折合 {summary.total*CRYSTALS:,} 水晶', 'secondary'))
        dialog.ok_button.hide()
        self._open(dialog)

    def _share(self):
        self._open(Share(self, self.summary, self.uid))

    def _prepare_export(self):
        self._exporting = start_export(self) if not self.mobile_dialog else None

    def _mobile(self):
        if self.mobile_dialog is None:
            dialog = self.mobile_dialog = MobileDialog(self)
            dialog.refresh(self._exporting)
            self._exporting = None
            for closed in (dialog.accepted, dialog.rejected):
                closed.connect(self._mobile_closed)
            self._open(dialog)

    def _mobile_closed(self):
        self.mobile_dialog = None

    def _open(self, dialog):
        """弹窗关掉就删，不留在窗口里。"""
        for closed in (dialog.accepted, dialog.rejected):
            closed.connect(dialog.deleteLater)
        dialog.open()
        dialog.cancel_button.setFocus()

    def _add_account(self):
        dialog = AccountDialog(self)
        dialog.accepted.connect(lambda: self._switch_account(dialog.uid))
        self._open(dialog)
        dialog.entry.setFocus()

    def _switch_account(self, uid):
        self.notice.hide()
        self.reload(uid)

    def _remove(self):
        uid = self.uid
        if not uid or self._stop:
            return
        count = f'{self._record_count} 条记录' if self._record_count is not None else '记录文件（无法读取条数）'
        message = f'UID {uid} 的 {count}会从这台电脑上删掉。游戏里只能查到最近半年，更早的找不回来。'
        if not confirm(self, '删除当前账号的抽卡记录？', message, '删除', danger=True):
            return
        if self._stop or self.uid != uid:
            return
        self.notice.hide()
        try:
            self.store.delete(uid)
        except GachaError as error:
            self._tell(error.problem)
            return
        self.reload()

    # 导入 ----------------------------------------------------------------
    def _press(self):
        if self._stop:  # 正在导入，这一下是取消：等任务停下来
            self._stop.set()
            self._set_buttons('正在取消', 'x', 'secondary', usable=False)
            return
        self._stop = threading.Event()
        self.notice.hide()
        self.empty_title.setText('正在导入')
        self._set_buttons('取消', 'x', 'secondary')
        for widget in (self.account, self.add_account, self.remove, self.mobile):
            widget.setEnabled(False)
        self._show_progress(None, 0, 0)
        threading.Thread(target=self._work, args=(self._stop,), name='GachaImport', daemon=True).start()

    def _work(self, stop):
        result = Result(problem=PROBLEMS['start'])
        try:
            result = self._import(self.store, self.progress.emit, stop)
        finally:  # 出了没想到的错，按钮也要恢复
            self.finished.emit(result)

    def _show_progress(self, pool, number, count):
        text, steps = (self.when, self.steps) if self.uid else (self.empty_text, self.empty_steps)
        idle = '正在打开游戏里的破幕记录' if sys.platform == 'win32' else '正在读取本地登录态并连接破幕记录'
        text.setText(f'正在读取{pool.name} · 第 {number} 页 · {count} 条' if pool else idle)
        steps.set(POOLS.index(pool) if pool else 0, count)

    def _done(self, result):
        self._stop = None
        for widget in (self.account, self.add_account, self.remove, self.mobile):
            widget.setEnabled(True)
        self.reload(result.uid)
        added = sum(result.added.values())
        if result.problem == PROBLEMS['stopped']:
            show_toast(self, result.problem[0])
        elif result.problem:
            self._tell(result.problem, f'读完的 {added} 条已经存好。' if added else '')
        else:
            show_toast(self, f'导入完成，新增 {added} 条' if added else '已经是最新的，没有新记录', tone='success')

    def dispose(self):
        """关软件时让后台线程停下。"""
        if self._stop:
            self._stop.set()


def moment(stamp):
    """今天的只写几点，其余写日期。"""
    when, now = time.localtime(stamp), time.localtime()
    clock = time.strftime('%H:%M', when)
    if when[:3] == now[:3]:
        return f'今天 {clock}'
    year = f'{when.tm_year} 年 ' if when.tm_year != now.tm_year else ''
    return f'{year}{when.tm_mon} 月 {when.tm_mday} 日 {clock}'
