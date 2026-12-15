# -*- coding: utf-8 -*-
"""邻区功能主窗口：邻区数据导入、图层关联、邻区显示、邻区规划与导出。

与 neighbor_store（库）、neighbor_tool（地图工具）配合；本模块只负责界面与业务编排，
不直接操作数据提供者，所有查询都走 NeighborStore 的索引。
"""
import csv
import os

from qgis.core import (
    Qgis,
    QgsFeature,
    QgsField,
    QgsFields,
    QgsMessageLog,
    QgsProject,
    QgsVectorFileWriter,
    QgsVectorLayer,
    QgsCoordinateTransformContext,
)
from qgis.PyQt.QtCore import Qt, QVariant, QSettings
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressDialog,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from .sources import open_source
from .neighbor_store import NeighborStore, IndexCancelled, normalize_cgi
from .utils import meta_type
from .neighbor_tool import (
    COLOR_IN, COLOR_MAIN, COLOR_OUT,
    FeaturePickerDialog, _Bands,
    NeighborPlanTool, NeighborShowTool,
    bearing_degrees, collect_features_at, distance_meters, find_by_cgi,
    outline_color_for,
)

SOURCE_SETTING = 'excel_shape/neighbor_source'
COLOR_SETTING_OUT = 'excel_shape/nbr_color_out'
COLOR_SETTING_IN = 'excel_shape/nbr_color_in'
COLOR_SETTING_EXIST = 'excel_shape/nbr_color_exist'
COLOR_SETTING_NEW = 'excel_shape/nbr_color_new'

COLOR_EXIST = '#2e9e4f'   # 规划页：已有邻区（绿）
COLOR_NEW = '#e53935'     # 规划页：新规划邻区（红）
COLOR_SELECT = '#ff9800'  # 主小区 / 选中行的描边

HELP_HTML = """
<style>
  body { font-family: "Microsoft YaHei", "PingFang SC", sans-serif; font-size: 13px; color: #333; }
  h3 { color: #1f6f8b; margin: 14px 0 6px 0; }
  h4 { color: #444; margin: 10px 0 4px 0; }
  li { margin: 3px 0; }
  .tip { color: #b26a00; }
  .warn { color: #c62828; }
  code { background: #f2f4f6; padding: 0 3px; border-radius: 2px; }
  table { border-collapse: collapse; margin: 4px 0 8px 0; }
  th, td { border: 1px solid #d0d7de; padding: 3px 6px; font-size: 12px; }
  th { background: #eef4f7; }
</style>

<h3>一、这个窗口能做什么</h3>
<ul>
  <li><b>邻区显示</b>：导入现网邻区表（主小区 CGI → 邻区 CGI）后，点地图上的小区图形，直接看到它的邻区连线。</li>
  <li><b>邻区规划</b>：不导入数据也能用，点两个图形就建立一条主邻关系，最后导成 Excel 邻区表。</li>
  <li><b>邻区数据</b>：导入邻区表建本地库、给工参图层指定 CGI 字段。</li>
</ul>

<h3>二、准备工作</h3>
<h4>1. 图层</h4>
<ul>
  <li>加载工参图层（点/面均可），尽量让图层里带 <b>CGI</b> 字段；没有也能规划，但导出的是「图层名#要素ID」临时标识。</li>
  <li>多个图层可以同时参与，坐标系不一致时连线会错位，建议统一到 EPSG:4326 / 4490。</li>
</ul>
<h4>2. 邻区表（仅「邻区显示」需要）</h4>
<ul>
  <li>CSV / Excel 均可，至少两列：<b>主小区 CGI</b>、<b>邻区 CGI</b>；列名不固定，导入时自己选。</li>
  <li>导入后在源文件旁生成 <code>文件名.nbr.sqlite</code>。源文件在 OneDrive 等同步盘时，库文件自动放到 QGIS 本地缓存，避免大文件反复上传。</li>
</ul>

<h3>三、邻区数据页</h3>
<ol>
  <li>「浏览...」选邻区表 → 选工作表和「主小区 CGI 列」「邻区 CGI 列」→「导入并建立数据库」。</li>
  <li>状态行会显示对数、主小区数、邻区数、库体积与路径；「删除数据库」只是删缓存，不动原始表。</li>
  <li>「图层关联」表里给每个参与图层选 <b>CGI 字段</b>（必填）和 <b>名称字段</b>（可选，仅用于界面显示）。</li>
  <li>字段名不统一时点「自动识别 CGI 字段」，按 cgi / ecgi / 小区标识等关键字猜一次。</li>
</ol>

<h3>四、邻区显示页</h3>
<ol>
  <li>点「开始显示（点击图形）」→ 光标变十字 → 点地图上的小区。</li>
  <li>结果表列出：方向（出邻区 / 入邻区）、邻区 CGI、名称、距离、关系（双向 / 单向）。</li>
  <li>出邻区用第一种颜色画线（默认青），入邻区用第二种颜色（默认橙）；线宽不同，便于区分「我配了谁」和「谁配了我」。</li>
  <li><b>命中的邻区图形会描红框</b>；如果图形本身已经是红色，自动改用青色描边，避免看不清。</li>
  <li>点别的图形会清掉上一次的线；右键或「清除拉线」手动清。</li>
  <li>「每个主小区最多显示 N 个」用于防止邻区过多时画面糊成一团。</li>
  <li>双击结果表某行可把地图居中到该邻区。</li>
</ol>
<p class="tip">技巧：只看「单向」就能快速找出漏配邻区——现网最常见的隐性问题，一条线只有一头有。</p>

<h3>五、邻区规划页</h3>
<ol>
  <li>点「开始规划（先点主小区，再点邻区）」→ 第一次点主小区，第二次点邻区，一对即完成；之后继续点主小区可连续规划。</li>
  <li>点到多个图形重叠时会弹窗列出候选，可单选，也可「全选」一次性建多对。</li>
  <li>选中主小区后：<b>现网已有邻区画绿线</b>、<b>本次新规划画红线</b>，主小区描橙框、邻区描红框（红的改青）。</li>
  <li><b>规划是对称的</b>：规划 A→B 后，再点 B 也能看到 B—A 的红线；导出时自动带反向关系。</li>
  <li>点规划表任意一行（可按住 Ctrl / Shift 多选）→ 地图上只显示这些行的拉线，方便核对。</li>
  <li>「删除选中行」「清空」管理待导出清单；「导出 Excel」输出 8 列（方向、主邻 CGI/名称、距离、方位角、与现网）。</li>
  <li>「导出含反向关系」默认勾选：每对输出正向（主→邻）+ 反向（邻→主）两行，反向方位角自动 +180°，可直接当邻区关系表入库。</li>
</ol>

<h3>六、颜色与描边</h3>
<ul>
  <li>「邻区显示」页可改出邻区 / 入邻区线色；「邻区规划」页可改现有邻区 / 新规划线色。</li>
  <li>点色块按钮选择颜色，选择会记在本地设置里，下次打开沿用。</li>
  <li>红框描边规则：默认红 <code>#e53935</code>；原图形为红色时改用青 <code>#00b8d4</code>。</li>
</ul>

<h3>七、常见问题</h3>
<ul>
  <li><b>点图形没反应</b>：先在「邻区数据」页确认该图层已选 CGI 字段；图层需可见、比例尺不要过大。</li>
  <li><b>只有主小区、没有绿线</b>：还没导入邻区库，或该小区确实没有配邻区。</li>
  <li><b>规划表出现「图层名#123」</b>：该图层没设 CGI 字段，用的是要素 ID；在「邻区数据」页补上 CGI 字段后重新规划即可。</li>
  <li><b>「与现网」显示「未核对」</b>：还没导入邻区库，属于正常提示；导入后重新规划会自动判「新增 / 已存在」。</li>
  <li><b>线太密看不清</b>：调小「每个主小区最多显示」，或在规划页用点行方式只看关心的那几对。</li>
</ul>
"""

CGI_HINTS = ('cgi', 'ecgi', '小区标识', '小区id')
NAME_HINTS = ('名称', 'name', '小区名', '站名')


def _guess_field(headers, hints):
    """优先找包含关键字的列，其次找完全相等的列。"""
    low = [str(h).strip().lower() for h in headers]
    for i, text in enumerate(low):
        if any(h in text for h in hints):
            return headers[i]
    return ''


def _compare_text(exists):
    """与现网比对结果：None 表示未导入邻区库、无从比对。"""
    if exists is None:
        return '未核对'
    return '已存在' if exists else '新增'


def _guess_cgi_field(headers, hints):
    """先找「同时像 CGI 又像方向」的列（如 主小区CGI / 邻区CGI），找不到再退回关键字。"""
    for h in headers:
        low = str(h).strip().lower()
        if any(x in low for x in hints) and any(k in low for k in ('cgi', 'ecgi', '标识')):
            return h
    return _guess_field(headers, hints)


class ColorButton(QPushButton):
    """颜色选择按钮：按钮本身就是色块，点击弹 QColorDialog；值记在 QSettings。"""

    def __init__(self, color, label='', setting_key='', parent=None):
        super().__init__(parent)
        self._label = label
        self._setting = setting_key
        self._color = QColor(color)
        if setting_key:
            saved = str(QSettings().value(setting_key, '') or '')
            if saved and QColor(saved).isValid():
                self._color = QColor(saved)
        self.setToolTip('点击选择颜色')
        self.setMinimumWidth(96)
        self.clicked.connect(self._pick)
        self._refresh()

    def color(self):
        return QColor(self._color)

    def color_name(self):
        return self._color.name()

    def setColor(self, color):
        self._color = QColor(color)
        self._refresh()

    def _refresh(self):
        # 按亮度切前景色，浅色底也能看清文字
        r, g, b = self._color.red(), self._color.green(), self._color.blue()
        fg = '#ffffff' if (r * 299 + g * 587 + b * 114) / 1000 < 150 else '#222222'
        self.setText('%s ●' % self._label if self._label else '●')
        self.setStyleSheet(
            'QPushButton { background:%s; color:%s; border:1px solid #8a8a8a;'
            ' border-radius:3px; padding:2px 8px; }' % (self._color.name(), fg))

    def _pick(self):
        picked = QColorDialog.getColor(self._color, self, '选择颜色')
        if picked.isValid():
            self.setColor(picked)
            if self._setting:
                QSettings().setValue(self._setting, picked.name())


class NeighborDialog(QDialog):
    """「邻区显示 / 邻区规划」共用窗口。"""

    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.iface = iface
        self.canvas = iface.mapCanvas() if iface is not None else None
        self.setWindowTitle('邻区显示与规划')
        self.resize(880, 640)

        self.store = None
        self.store_path = ''
        self._source = None
        self._layer_rows = []          # [(layer, cgi_combo, name_combo)]
        self._bands = _Bands(self.canvas) if self.canvas is not None else None
        self._show_tool = NeighborShowTool(self.canvas, self) if self.canvas is not None else None
        self._plan_tool = NeighborPlanTool(self.canvas, self) if self.canvas is not None else None
        self._active_tool = None
        self.pending = []              # 规划结果 [{main_cgi,...}]

        self._build_ui()
        self._restore_source()
        self._refresh_layer_table()

        project = QgsProject.instance()
        project.layersAdded.connect(self._refresh_layer_table)
        project.layersRemoved.connect(self._refresh_layer_table)

    # ============================ 界面 ============================
    def _build_ui(self):
        root = QVBoxLayout(self)
        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_data_tab(), '邻区数据')
        self.tabs.addTab(self._build_show_tab(), '邻区显示')
        self.tabs.addTab(self._build_plan_tab(), '邻区规划')
        self.tabs.addTab(self._build_help_tab(), '使用说明')
        self.tabs.currentChanged.connect(self._on_tab_changed)
        root.addWidget(self.tabs)
        bar = QHBoxLayout()
        bar.addStretch()
        btn_close = QPushButton('关闭')
        btn_close.clicked.connect(self.close)
        bar.addWidget(btn_close)
        root.addLayout(bar)

    def _build_data_tab(self):
        page = QWidget()
        root = QVBoxLayout(page)

        grp = QGroupBox('邻区数据（主小区 CGI → 邻区 CGI）')
        form = QFormLayout(grp)
        self.edit_file = QLineEdit()
        self.edit_file.setReadOnly(True)
        self.edit_file.setPlaceholderText('选择 CSV / Excel 邻区表')
        btn_file = QPushButton('浏览...')
        btn_file.clicked.connect(self.on_browse)
        row = QHBoxLayout()
        row.addWidget(self.edit_file, 1)
        row.addWidget(btn_file)
        form.addRow('邻区表:', row)

        self.cmb_sheet = QComboBox()
        self.cmb_sheet.currentIndexChanged.connect(self._on_sheet_changed)
        form.addRow('工作表:', self.cmb_sheet)

        self.cmb_main = QComboBox()
        self.cmb_nbr = QComboBox()
        form.addRow('主小区 CGI 列:', self.cmb_main)
        form.addRow('邻区 CGI 列:', self.cmb_nbr)

        row2 = QHBoxLayout()
        self.btn_import = QPushButton('导入并建立数据库')
        self.btn_import.clicked.connect(self.on_import)
        row2.addWidget(self.btn_import)
        self.btn_drop_db = QPushButton('删除数据库')
        self.btn_drop_db.setToolTip('只删除本插件生成的 .nbr.sqlite 缓存，不动原始邻区表')
        self.btn_drop_db.clicked.connect(self.on_drop_db)
        row2.addWidget(self.btn_drop_db)
        row2.addStretch()
        form.addRow('数据库:', row2)
        root.addWidget(grp)

        self.lbl_data = QLabel('尚未导入邻区数据。')
        self.lbl_data.setWordWrap(True)
        self.lbl_data.setStyleSheet('color:#666;')
        root.addWidget(self.lbl_data)

        grp2 = QGroupBox('图层关联（用于把 CGI 落到地图图形上）')
        v2 = QVBoxLayout(grp2)
        tip = QLabel('给每个含 CGI 的图层指定 CGI 字段；「名称字段」只用于显示，可留空。'
                     '改完点「重新匹配」即可，不需要重新导入数据。')
        tip.setWordWrap(True)
        tip.setStyleSheet('color:#666;')
        v2.addWidget(tip)
        self.table_layers = QTableWidget(0, 4)
        self.table_layers.setHorizontalHeaderLabels(['图层', 'CGI 字段', '名称字段', '要素数'])
        self.table_layers.verticalHeader().setVisible(False)
        self.table_layers.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        header = self.table_layers.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in (1, 2, 3):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        v2.addWidget(self.table_layers, 1)
        row3 = QHBoxLayout()
        btn_reload = QPushButton('重新匹配')
        btn_reload.clicked.connect(self._refresh_layer_table)
        row3.addWidget(btn_reload)
        btn_auto = QPushButton('自动识别 CGI 字段')
        btn_auto.clicked.connect(self._auto_pick_fields)
        row3.addWidget(btn_auto)
        row3.addStretch()
        v2.addLayout(row3)
        root.addWidget(grp2, 1)
        return page

    def _build_show_tab(self):
        page = QWidget()
        root = QVBoxLayout(page)
        row = QHBoxLayout()
        self.btn_show = QPushButton('开始显示（点击图形）')
        self.btn_show.setCheckable(True)
        self.btn_show.clicked.connect(self.on_toggle_show)
        row.addWidget(self.btn_show)
        btn_clear = QPushButton('清除拉线')
        btn_clear.clicked.connect(self.on_clear)
        row.addWidget(btn_clear)
        row.addStretch()
        root.addLayout(row)

        opts = QHBoxLayout()
        self.chk_in = QCheckBox('同时显示入邻区（谁把我配成了邻区）')
        self.chk_in.setChecked(True)
        opts.addWidget(self.chk_in)
        opts.addSpacing(12)
        opts.addWidget(QLabel('每个主小区最多显示:'))
        self.spin_max = QSpinBox()
        self.spin_max.setRange(5, 500)
        self.spin_max.setValue(50)
        opts.addWidget(self.spin_max)
        opts.addWidget(QLabel('个'))
        opts.addStretch()
        root.addLayout(opts)

        color_row = QHBoxLayout()
        color_row.addWidget(QLabel('拉线颜色:'))
        self.btn_color_out = ColorButton(COLOR_OUT, '出邻区', COLOR_SETTING_OUT)
        color_row.addWidget(self.btn_color_out)
        self.btn_color_in = ColorButton(COLOR_IN, '入邻区', COLOR_SETTING_IN)
        color_row.addWidget(self.btn_color_in)
        color_row.addSpacing(8)
        color_row.addWidget(QLabel('命中的邻区图形描边为红色（原图形已是红色时自动改用青色）'))
        color_row.addStretch()
        root.addLayout(color_row)

        self.lbl_show = QLabel('选「开始显示」后，点击地图上的小区图形即可拉出邻区连线；命中的邻区图形会描红框，'
                               '点别处自动清掉上一次。')
        self.lbl_show.setWordWrap(True)
        self.lbl_show.setStyleSheet('color:#666;')
        root.addWidget(self.lbl_show)

        self.table_show = QTableWidget(0, 5)
        self.table_show.setHorizontalHeaderLabels(['方向', '邻区 CGI', '名称', '距离(米)', '关系'])
        self.table_show.verticalHeader().setVisible(False)
        self.table_show.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table_show.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        header = self.table_show.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)   # 方向
        self.table_show.setColumnWidth(0, 80)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        self.table_show.cellDoubleClicked.connect(self._zoom_to_row)
        root.addWidget(self.table_show, 1)
        return page

    def _build_plan_tab(self):
        page = QWidget()
        root = QVBoxLayout(page)
        row = QHBoxLayout()
        self.btn_plan = QPushButton('开始规划（先点主小区，再点邻区）')
        self.btn_plan.setCheckable(True)
        self.btn_plan.clicked.connect(self.on_toggle_plan)
        row.addWidget(self.btn_plan)
        btn_del = QPushButton('删除选中行')
        btn_del.clicked.connect(self.on_delete_rows)
        row.addWidget(btn_del)
        btn_clear = QPushButton('清空')
        btn_clear.clicked.connect(self.on_clear_pending)
        row.addWidget(btn_clear)
        row.addStretch()
        root.addLayout(row)

        color_row = QHBoxLayout()
        color_row.addWidget(QLabel('拉线颜色:'))
        self.btn_color_exist = ColorButton(COLOR_EXIST, '现有邻区', COLOR_SETTING_EXIST)
        color_row.addWidget(self.btn_color_exist)
        self.btn_color_new = ColorButton(COLOR_NEW, '新规划', COLOR_SETTING_NEW)
        color_row.addWidget(self.btn_color_new)
        color_row.addSpacing(8)
        color_row.addWidget(QLabel('选中行/主小区描边为橙色；邻区图形描边为红（原图形已是红色时改用青色）'))
        color_row.addStretch()
        root.addLayout(color_row)

        self.lbl_plan = QLabel('点「开始规划」后即可直接点击图形：第一次点击选中主小区，第二次点击选中邻区即完成一对，'
                               '可继续点主小区连续规划；右键取消当前这一次选择，点到的图形重叠时会弹窗让你选。'
                               '本功能不依赖邻区数据：未导入时也能手动规划（「与现网」列显示为「未核对」，导入后可自动比对）。'
                               '选主小区后：已有邻区画绿线、新规划画红线；点表格某行（可 Ctrl/Shift 多选）回看该行拉线。')
        self.lbl_plan.setWordWrap(True)
        self.lbl_plan.setStyleSheet('color:#666;')
        root.addWidget(self.lbl_plan)

        self.table_plan = QTableWidget(0, 6)
        self.table_plan.setHorizontalHeaderLabels(
            ['主小区 CGI', '主小区名称', '邻区 CGI', '邻区名称', '距离(米)', '与现网'])
        self.table_plan.verticalHeader().setVisible(False)
        self.table_plan.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table_plan.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        # 可多选：选中几行就同时显示这几行的邻区拉线
        self.table_plan.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        header = self.table_plan.horizontalHeader()
        for col in (0, 1, 2, 3):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.Stretch)
        for col in (4, 5):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        self.table_plan.itemSelectionChanged.connect(self.on_plan_selection_changed)
        root.addWidget(self.table_plan, 1)

        row2 = QHBoxLayout()
        self.btn_export = QPushButton('导出 Excel')
        self.btn_export.setMinimumWidth(110)      # 别被后面的复选框挤到裁字
        self.btn_export.clicked.connect(self.on_export)
        row2.addWidget(self.btn_export)
        self.chk_reverse = QCheckBox('导出含反向关系（邻区 → 主小区）')
        self.chk_reverse.setChecked(True)
        self.chk_reverse.setToolTip('勾选后每个规划对导出两行：正向（主→邻）与反向（邻→主），可直接导入邻区表')
        row2.addWidget(self.chk_reverse)
        row2.addStretch()
        self.lbl_plan_count = QLabel('待导出 0 对')
        self.lbl_plan_count.setStyleSheet('color:#666;')
        row2.addWidget(self.lbl_plan_count)
        root.addLayout(row2)
        return page

    def _build_help_tab(self):
        page = QWidget()
        root = QVBoxLayout(page)
        browser = QTextBrowser()
        browser.setOpenExternalLinks(True)
        browser.setHtml(HELP_HTML)
        browser.setStyleSheet('QTextBrowser { background:#ffffff; border:1px solid #d0d7de; }')
        root.addWidget(browser)
        return page

    # ============================ 数据导入 ============================
    def _restore_source(self):
        path = str(QSettings().value(SOURCE_SETTING, '') or '')
        if path and os.path.isfile(path):
            self._load_source(path)

    def on_browse(self):
        path, _ = QFileDialog.getOpenFileName(
            self, '选择邻区表', '', '表格文件 (*.csv *.xlsx *.xlsm *.xls *.xlsb);;所有文件 (*.*)')
        if not path:
            return
        self._load_source(path)

    def _load_source(self, path):
        src, err = open_source(path)
        if err:
            QMessageBox.critical(self, '读取失败', '无法读取文件:\n%s' % err)
            return
        self._source = src
        self.edit_file.setText(path)
        self.cmb_sheet.blockSignals(True)
        self.cmb_sheet.clear()
        try:
            names = src.names()
        except Exception as exc:            # 个别驱动报错只在这时暴露
            QMessageBox.critical(self, '读取失败', str(exc))
            return
        self.cmb_sheet.addItems(names)
        self.cmb_sheet.blockSignals(False)
        self._on_sheet_changed()
        self._open_existing_store(path)

    def _on_sheet_changed(self):
        if self._source is None:
            return
        sheet = self.cmb_sheet.currentText()
        try:
            headers = self._source.header(sheet)
        except Exception as exc:
            QgsMessageLog.logMessage('读取表头失败: %s' % exc,
                                     'Shape_Layer_Tools', Qgis.MessageLevel.Warning)
            headers = []
        self.cmb_main.clear()
        self.cmb_nbr.clear()
        for h in headers:
            if not h:
                continue
            self.cmb_main.addItem(h)
            self.cmb_nbr.addItem(h)
        main_guess = _guess_cgi_field(headers, ('主', 'main', '源'))
        nbr_guess = _guess_cgi_field(headers, ('邻', 'nbr', 'neigh'))
        if main_guess:
            self.cmb_main.setCurrentText(main_guess)
        if nbr_guess:
            self.cmb_nbr.setCurrentText(nbr_guess)

    def _open_existing_store(self, path):
        self.store = NeighborStore(path)
        self.store_path = self.store.path
        if self.store.is_ready():
            self._update_data_label()
        else:
            self.lbl_data.setText('该邻区表还没有数据库，点「导入并建立数据库」后即可使用。')

    def on_import(self):
        if self._source is None:
            QMessageBox.warning(self, '提示', '请先选择邻区表。')
            return
        main_field = self.cmb_main.currentText()
        nbr_field = self.cmb_nbr.currentText()
        if not main_field or not nbr_field:
            QMessageBox.warning(self, '提示', '请选择主小区 CGI 列和邻区 CGI 列。')
            return
        if main_field == nbr_field:
            QMessageBox.warning(self, '提示', '主小区列和邻区列不能是同一列。')
            return
        sheet = self.cmb_sheet.currentText()
        try:
            rows = self._source.all_rows(sheet)
        except Exception as exc:
            QMessageBox.critical(self, '读取失败', str(exc))
            return
        if not rows:
            QMessageBox.warning(self, '提示', '表格没有数据行。')
            return

        store = NeighborStore(self.edit_file.text())
        dlg = QProgressDialog('正在建立邻区数据库...', '取消', 0, 100, self)
        dlg.setWindowTitle('建立邻区数据库')
        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        dlg.setMinimumDuration(0)

        def progress(done, total):
            dlg.setMaximum(total)
            dlg.setValue(done)

        def cancelled():
            return dlg.wasCanceled()

        try:
            pairs, mains, nbrs = store.build(rows, main_field, nbr_field, progress, cancelled)
        except IndexCancelled:
            dlg.close()
            QMessageBox.information(self, '已取消', '建库已取消，未写入任何数据。')
            return
        except Exception as exc:
            dlg.close()
            QMessageBox.critical(self, '建立数据库失败', str(exc))
            return
        dlg.close()
        self.store = store
        self.store_path = store.path
        QSettings().setValue(SOURCE_SETTING, self.edit_file.text())
        self._update_data_label()
        QMessageBox.information(
            self, '完成',
            '邻区数据库已建立：%s 对邻区、%s 个主小区、%s 个邻区。\n'
            '库文件: %s' % (format(pairs, ','), format(mains, ','), format(nbrs, ','),
                          store.path))

    def on_drop_db(self):
        if self.store is None:
            return
        if not self.store.exists():
            QMessageBox.information(self, '提示', '当前没有可删除的数据库。')
            return
        ans = QMessageBox.question(self, '确认删除', '删除邻区数据库缓存？原始邻区表不受影响。',
                                   QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                   QMessageBox.StandardButton.No)
        if ans != QMessageBox.StandardButton.Yes:
            return
        self.store.drop()
        self.lbl_data.setText('数据库已删除。')

    def _update_data_label(self):
        if self.store is None or not self.store.is_ready():
            return
        meta = self.store.meta()
        self.lbl_data.setText(
            '数据库就绪：%s 对邻区 / %s 个主小区 / %s 个邻区，建立于 %s\n库文件：%s' % (
                format(int(meta.get('pair_count', 0)), ','),
                format(int(meta.get('main_count', 0)), ','),
                format(int(meta.get('nbr_count', 0)), ','),
                meta.get('built_at', '未知'),
                self.store.path))

    # ============================ 图层关联 ============================
    def _refresh_layer_table(self, *_args):
        if not hasattr(self, 'table_layers'):
            return
        prev = {}
        for layer, cgi_combo, name_combo in self._layer_rows:
            prev[layer.id()] = (cgi_combo.currentText(), name_combo.currentText())

        layers = [ly for ly in QgsProject.instance().mapLayers().values()
                  if isinstance(ly, QgsVectorLayer) and ly.isValid()]
        layers.sort(key=lambda ly: ly.name())
        self._layer_rows = []
        self.table_layers.setUpdatesEnabled(False)
        self.table_layers.setRowCount(len(layers))
        for row, layer in enumerate(layers):
            names = list(layer.fields().names())
            cgi_combo = QComboBox()
            cgi_combo.addItem('（不参与）', '')
            for n in names:
                cgi_combo.addItem(n, n)
            name_combo = QComboBox()
            name_combo.addItem('（无）', '')
            for n in names:
                name_combo.addItem(n, n)

            old = prev.get(layer.id())
            if old:
                cgi = old[0]
                name = old[1]
            else:
                cgi = _guess_field(names, CGI_HINTS)
                name = _guess_field(names, NAME_HINTS)
            idx = cgi_combo.findData(cgi)
            cgi_combo.setCurrentIndex(idx if idx >= 0 else 0)
            idx = name_combo.findData(name)
            name_combo.setCurrentIndex(idx if idx >= 0 else 0)

            item = QTableWidgetItem(layer.name())
            item.setToolTip(layer.source())
            self.table_layers.setItem(row, 0, item)
            self.table_layers.setCellWidget(row, 1, cgi_combo)
            self.table_layers.setCellWidget(row, 2, name_combo)
            count_item = QTableWidgetItem(str(layer.featureCount() or 0))
            count_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.table_layers.setItem(row, 3, count_item)
            self._layer_rows.append((layer, cgi_combo, name_combo))
        self.table_layers.setUpdatesEnabled(True)

    def _auto_pick_fields(self):
        for layer, cgi_combo, name_combo in self._layer_rows:
            names = list(layer.fields().names())
            cgi = _guess_field(names, CGI_HINTS)
            name = _guess_field(names, NAME_HINTS)
            idx = cgi_combo.findData(cgi)
            if idx >= 0:
                cgi_combo.setCurrentIndex(idx)
            idx = name_combo.findData(name)
            if idx >= 0:
                name_combo.setCurrentIndex(idx)
        self.lbl_show.setText('已按字段名自动识别 CGI / 名称列，可在「邻区数据」页手动调整。')

    def layer_bindings(self, require_cgi=True):
        """返回 [(layer, cgi_field, name_field)]。

        require_cgi=True（邻区显示/反查用）：跳过未指定 CGI 字段的图层；
        require_cgi=False（手动规划用）：所有矢量图层都参与点选，没有 CGI 字段
        的图层用「图层名#要素ID」临时标识，这样不导入邻区数据也能规划。
        """
        out = []
        for layer, cgi_combo, name_combo in self._layer_rows:
            cgi = cgi_combo.currentText() if cgi_combo.currentIndex() > 0 else ''
            name = name_combo.currentText() if name_combo.currentIndex() > 0 else ''
            if cgi or not require_cgi:
                out.append((layer, cgi, name))
        return out

    # ============================ 点选与显示 ============================
    def _store_ready(self):
        return self.store is not None and self.store.is_ready()

    def pick_at(self, point, tool=None):
        """工具点击时调用：返回选中的 FeatureRef 列表；没点到返回 None。

        邻区显示必须有库（要查邻区对）；邻区规划不需要——没导入邻区数据时，
        用户仍然可以直接点图形手动配主邻关系。
        """
        planning = isinstance(tool, NeighborPlanTool)
        if not planning and not self._store_ready():
            self._say('还没有导入邻区数据，先在「邻区数据」页导入并建立数据库。')
            return None
        bindings = self.layer_bindings(require_cgi=not planning)
        if not bindings:
            if planning:
                self._say('工程里还没有可用的矢量图层，请先加载工参图层。')
            else:
                self._say('还没有关联图层：到「邻区数据」页给含 CGI 的图层选择 CGI 字段。')
            return None
        refs = collect_features_at(self.canvas, point, bindings,
                                   require_cgi=not planning)
        if not refs:
            self.on_clear()
            self._say('此处没有点中图形。')
            return None
        if len(refs) > 1:
            dlg = FeaturePickerDialog(refs, self, '此处有 %d 个图形重叠' % len(refs))
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return None
            refs = dlg.selected_features()
            if not refs:
                return None
        return refs

    def show_neighbors(self, refs):
        if self._bands is None or not self._store_ready():
            return
        self._bands.clear()
        max_n = self.spin_max.value()
        show_in = self.chk_in.isChecked()
        color_out = self.btn_color_out.color_name()
        color_in = self.btn_color_in.color_name()
        cache = {}
        rows = []
        drawn = set()

        out_total = 0
        in_total = 0
        for ref in refs:
            self._bands.add_marker(ref.point, COLOR_MAIN, square=True, size=10)
            self._draw_outline(ref, COLOR_SELECT, 4)      # 主小区描边，便于看出点的是哪个
            out = self.store.neighbors(ref.cgi)[:max_n]
            inc = self.store.reverse(ref.cgi)[:max_n] if show_in else []
            out_total += len(out)
            in_total += len(inc)
            out_set = set(out)
            for cgi in out:
                if (ref.key, cgi) in drawn:
                    continue
                drawn.add((ref.key, cgi))
                nbr = self._resolve(cgi, cache)
                if show_in:
                    relation = '双向' if cgi in inc else '单向'
                else:
                    # 没开入邻区时不查反向列表，单独判断一次成对关系，避免把双向误标成单向
                    relation = '双向' if self.store.has_pair(cgi, ref.cgi) else '单向'
                rows.append(('出邻区', cgi, nbr, ref, relation))
                if nbr is not None:
                    self._bands.add_line(ref.point, nbr.point, color_out, 2)
                    self._bands.add_marker(nbr.point, color_out, size=8)
                    self._draw_outline(nbr, outline_color_for(nbr.layer, nbr.fid), 3)
            for cgi in inc:
                if cgi in out_set or (ref.key, cgi) in drawn:
                    continue
                drawn.add((ref.key, cgi))
                nbr = self._resolve(cgi, cache)
                rows.append(('入邻区', cgi, nbr, ref, '单向'))
                if nbr is not None:
                    self._bands.add_line(ref.point, nbr.point, color_in, 1)
                    self._bands.add_marker(nbr.point, color_in, size=7)
                    self._draw_outline(nbr, outline_color_for(nbr.layer, nbr.fid), 3)

        self._fill_show_table(rows)
        missing = sum(1 for r in rows if r[2] is None)
        if show_in:
            summary = '主小区 %s：出邻区 %d 个、入邻区 %d 个' % (
                '、'.join(r.label() for r in refs), out_total, in_total)
        else:
            summary = '主小区 %s：出邻区 %d 个' % ('、'.join(r.label() for r in refs), out_total)
        self.lbl_show.setText(summary + '；%d 个邻区在当前图层里找不到图形（未画线）。' % missing)

    def _fill_show_table(self, rows):
        self.table_show.setUpdatesEnabled(False)
        self.table_show.setRowCount(len(rows))
        for i, (direction, cgi, nbr, main_ref, relation) in enumerate(rows):
            name = nbr.name if nbr is not None else ''
            dist = ''
            if nbr is not None:
                dist = '%.0f' % distance_meters(main_ref.layer, main_ref.point, nbr.point)
            relation_text = relation if nbr is not None else '无图形'
            values = (direction, cgi, name, dist, relation_text)
            for c, text in enumerate(values):
                item = QTableWidgetItem(str(text))
                if c == 4 and relation_text == '单向':
                    item.setToolTip('单向：只有一方配置了邻区关系，建议补配')
                self.table_show.setItem(i, c, item)
        self.table_show.setUpdatesEnabled(True)

    def _resolve(self, cgi, cache):
        """把 CGI 落到某个图层的图形上；找不到返回 None。"""
        if cgi in cache:
            return cache[cgi]
        found = None
        for layer, cgi_field, name_field in self.layer_bindings():
            found = find_by_cgi(layer, cgi_field, cgi, name_field)
            if found is not None:
                break
        cache[cgi] = found
        return found

    def _zoom_to_row(self, row, _col=0):
        item = self.table_show.item(row, 1)
        if item is None:
            return
        ref = self._resolve(item.text(), {})
        if ref is None:
            return
        self._zoom_to(ref)

    def _zoom_to(self, ref):
        try:
            self.canvas.setCenter(ref.point)
            self.canvas.refresh()
        except (AttributeError, RuntimeError):
            pass

    def on_clear(self):
        if self._bands is not None:
            self._bands.clear()
        if hasattr(self, 'table_show'):
            self.table_show.setRowCount(0)

    # ============================ 规划 ============================
    def _draw_outline(self, ref, color, width=3):
        """给一个要素画轮廓（不填色），用于"命中的就是这块图形"的高亮。"""
        if self._bands is None or ref is None:
            return
        geom = getattr(ref, 'geom', None)
        if geom is None:
            return
        self._bands.add_outline(geom, color, width)

    def _pending_for(self, cgi):
        """取与某个小区相关的规划对：[(记录, 是否为反向), ...]。

        规划 A→B 时，语义上同时建立了 B→A 的邻区关系，所以点 B 时也要能
        画出 B—A 的线（无论现网库里有没有 B→A）。反向时返回记录的 True。
        """
        key = normalize_cgi(cgi)
        out = []
        for p in self.pending:
            if p['key'][0] == key:
                out.append((p, False))
            elif p['key'][1] == key:
                out.append((p, True))
        return out

    def _draw_plan_overview(self, mains):
        """规划页的连线：已有邻区绿色、本次新规划红色，并描出涉及的图形。

        规划对是双向的：点主小区 A 画 A—B，点邻区 B 也画 B—A，两边都能看到已规划关系。
        """
        if self._bands is None:
            return
        exist_color = self.btn_color_exist.color_name()
        new_color = self.btn_color_new.color_name()
        cache = {}
        for main in mains:
            self._draw_outline(main, COLOR_SELECT, 4)
            if self._store_ready():
                for cgi in self.store.neighbors(main.cgi):
                    nbr = self._resolve(cgi, cache)
                    if nbr is None:
                        continue
                    self._bands.add_line(main.point, nbr.point, exist_color, 2)
                    self._draw_outline(nbr, exist_color, 3)
            for p, reversed_ in self._pending_for(main.cgi):
                other = p['main_ref'] if reversed_ else p['nbr_ref']
                if other is None:
                    continue
                if self._store_ready() and self.store.has_pair(main.cgi, other.cgi):
                    continue      # 现网已有这条关系：上面已按绿色画过，不重复叠红线
                self._bands.add_line(main.point, other.point, new_color, 3)
                self._draw_outline(other, outline_color_for(other.layer, other.fid), 3)

    def on_mains_picked(self, refs):
        self._say('已选主小区 %s，请点击邻区图形（右键取消）。' %
                  '、'.join(r.label() for r in refs))
        if self._bands is not None:
            self._bands.clear()
            for ref in refs:
                self._bands.add_marker(ref.point, COLOR_MAIN, square=True, size=11)
            self._draw_plan_overview(refs)

    def on_mains_cleared(self):
        if self._bands is not None:
            self._bands.clear()
        self._say('已取消本次主小区选择，请重新点击主小区。')

    def on_pair_picked(self, mains, nbrs):
        if self._bands is not None:
            self._bands.clear()
        added = 0
        skipped = 0
        for main in mains:
            for nbr in nbrs:
                key = (normalize_cgi(main.cgi), normalize_cgi(nbr.cgi))
                if key[0] == key[1]:
                    skipped += 1
                    continue
                if any(p['key'] == key or p['key'] == (key[1], key[0])
                       for p in self.pending):
                    skipped += 1      # 正反向算同一对，避免 A→B 与 B→A 重复规划
                    continue
                dist = distance_meters(main.layer, main.point, nbr.point)
                self.pending.append({
                    'key': key,
                    'main_cgi': main.cgi, 'main_name': main.name,
                    'nbr_cgi': nbr.cgi, 'nbr_name': nbr.name,
                    'dist': dist,
                    'bearing': bearing_degrees(main.point, nbr.point),
                    # 没导入邻区库时无从比对，记 None（界面显示"未核对"，不谎报"新增"）
                    'exists': (self.store.has_pair(main.cgi, nbr.cgi)
                               if self._store_ready() else None),
                    # 留住点击时的引用，后续点行看拉线、画描边都直接用它
                    'main_ref': main, 'nbr_ref': nbr,
                })
                added += 1
        self._fill_plan_table()
        self._draw_plan_overview(mains)
        if added:
            self._say('已添加 %d 对邻区%s，继续点主小区。' % (
                added, '，%d 对重复（含反向）已跳过' % skipped if skipped else ''))
        else:
            self._say('没有新增邻区对（重复或主邻相同）。')

    def on_plan_selection_changed(self):
        """点击规划表某行（可多选）：画出这些行的主→邻拉线。"""
        rows = sorted({idx.row() for idx in self.table_plan.selectedIndexes()})
        if self._bands is None:
            return
        if not rows:
            self._bands.clear()
            return
        self._bands.clear()
        new_color = self.btn_color_new.color_name()
        shown = 0
        for row in rows:
            if not 0 <= row < len(self.pending):
                continue
            p = self.pending[row]
            main_ref, nbr_ref = p.get('main_ref'), p.get('nbr_ref')
            if main_ref is None:
                continue
            self._bands.add_marker(main_ref.point, COLOR_MAIN, square=True, size=10)
            self._draw_outline(main_ref, COLOR_SELECT, 4)
            if nbr_ref is None:
                continue
            self._bands.add_line(main_ref.point, nbr_ref.point, new_color, 3)
            self._bands.add_marker(nbr_ref.point, new_color, size=8)
            self._draw_outline(nbr_ref, outline_color_for(nbr_ref.layer, nbr_ref.fid), 3)
            shown += 1
        self._say('已显示选中 %d 行的邻区拉线（可按住 Ctrl / Shift 多选）。' % shown)

    def _fill_plan_table(self):
        self.table_plan.setUpdatesEnabled(False)
        self.table_plan.setRowCount(len(self.pending))
        for i, p in enumerate(self.pending):
            compare_text = _compare_text(p['exists'])
            values = (p['main_cgi'], p['main_name'], p['nbr_cgi'], p['nbr_name'],
                      '%.0f' % p['dist'], compare_text)
            for c, text in enumerate(values):
                item = QTableWidgetItem(str(text))
                if c == 5:
                    if p['exists'] is None:
                        item.setToolTip('未导入邻区数据，无法比对现网；导入后重新规划即可核对')
                    elif p['exists']:
                        item.setToolTip('现网邻区表里已有这一对，导出后可用于核对')
                if c in (0, 2) and '#' in str(text):
                    item.setToolTip('该图层未指定 CGI 字段，用「图层名#要素ID」代替；'
                                    '在「邻区数据」页选定 CGI 字段可导出真实 CGI')
                if c == 0:
                    item.setToolTip('这一对同时生成反向关系：%s → %s（导出含「方向」列）'
                                    % (p['nbr_cgi'], p['main_cgi']))
                self.table_plan.setItem(i, c, item)
        self.table_plan.setUpdatesEnabled(True)
        self.lbl_plan_count.setText('待导出 %d 对' % len(self.pending))

    def on_delete_rows(self):
        rows = sorted({idx.row() for idx in self.table_plan.selectedIndexes()}, reverse=True)
        for row in rows:
            if 0 <= row < len(self.pending):
                self.pending.pop(row)
        self._fill_plan_table()
        if self._bands is not None:
            self._bands.clear()

    def on_clear_pending(self):
        if not self.pending:
            return
        ans = QMessageBox.question(self, '确认清空', '清空待导出的 %d 对邻区？' % len(self.pending),
                                   QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                   QMessageBox.StandardButton.No)
        if ans == QMessageBox.StandardButton.Yes:
            self.pending = []
            self._fill_plan_table()
            if self._bands is not None:
                self._bands.clear()

    def on_export(self):
        if not self.pending:
            QMessageBox.information(self, '提示', '还没有规划结果。')
            return
        default = os.path.join(os.path.expanduser('~'), '邻区规划.xlsx')
        path, _ = QFileDialog.getSaveFileName(self, '导出邻区规划', default,
                                              'Excel (*.xlsx);;CSV (*.csv)')
        if not path:
            return
        if not path.lower().endswith(('.xlsx', '.csv')):
            path += '.xlsx'
        try:
            if path.lower().endswith('.csv'):
                self._write_csv(path)
            else:
                self._write_xlsx(path)
        except Exception as exc:
            QMessageBox.critical(self, '导出失败', str(exc))
            return
        header, rows = self._export_rows()
        QMessageBox.information(
            self, '完成', '已导出 %d 对邻区（%s，共 %d 行）到:\n%s' % (
                len(self.pending), '含反向关系' if self.chk_reverse.isChecked()
                else '仅正向', len(rows), path))

    def _export_rows(self):
        """导出内容：每个规划对一行正向；勾选反向时再补一行「邻区 → 主小区」。

        正向/反向都写进同一张表，用「方向」列区分，可直接当邻区关系表导入。
        """
        header = ['方向', '主小区CGI', '主小区名称', '邻区CGI', '邻区名称',
                  '距离(米)', '方位角(度)', '与现网']
        with_reverse = self.chk_reverse.isChecked()
        rows = []
        for p in self.pending:
            rows.append(['正向', p['main_cgi'], p['main_name'], p['nbr_cgi'], p['nbr_name'],
                         '%.0f' % p['dist'], '%.0f' % p['bearing'],
                         _compare_text(p['exists'])])
            if not with_reverse:
                continue
            rev_exists = (self.store.has_pair(p['nbr_cgi'], p['main_cgi'])
                          if self._store_ready() else None)
            rows.append(['反向', p['nbr_cgi'], p['nbr_name'], p['main_cgi'], p['main_name'],
                         '%.0f' % p['dist'],
                         '%.0f' % ((p['bearing'] + 180.0) % 360.0),
                         _compare_text(rev_exists)])
        return header, rows

    def _write_xlsx(self, path):
        header, rows = self._export_rows()
        layer = QgsVectorLayer('None', '邻区规划', 'memory')
        if not layer.isValid():
            layer = QgsVectorLayer('NoGeometry', '邻区规划', 'memory')
        if not layer.isValid():
            raise RuntimeError('无法创建内存表。')
        provider = layer.dataProvider()
        fields = QgsFields()
        for name in header:
            fields.append(QgsField(name, meta_type(QVariant.String)))
        provider.addAttributes(fields)
        layer.updateFields()
        feats = []
        for values in rows:
            feat = QgsFeature()
            feat.setFields(fields)
            feat.setAttributes(values)
            feats.append(feat)
        provider.addFeatures(feats)
        opts = QgsVectorFileWriter.SaveVectorOptions()
        opts.driverName = 'XLSX'
        opts.fileEncoding = 'UTF-8'
        res = QgsVectorFileWriter.writeAsVectorFormatV3(
            layer, path, QgsCoordinateTransformContext(), opts)
        err = res[0] if isinstance(res, tuple) else res
        if err != QgsVectorFileWriter.WriterError.NoError:
            raise RuntimeError('写 xlsx 失败（错误码 %s），可改用 CSV 导出。' % err)

    def _write_csv(self, path):
        header, rows = self._export_rows()
        with open(path, 'w', newline='', encoding='utf-8-sig') as fh:
            writer = csv.writer(fh)
            writer.writerow(header)
            writer.writerows(rows)

    # ============================ 工具切换 ============================
    def _on_tab_changed(self, index):
        if index != 1 and self.btn_show.isChecked():
            self.on_toggle_show()
        if index != 2 and self.btn_plan.isChecked():
            self.on_toggle_plan()

    def on_toggle_show(self):
        if self.btn_show.isChecked():
            if not self._store_ready():
                self.btn_show.setChecked(False)
                QMessageBox.warning(self, '提示', '请先在「邻区数据」页导入邻区并建立数据库。')
                return
            self._activate(self._show_tool)
            self.btn_show.setText('停止显示')
        else:
            self._deactivate()
            self.btn_show.setText('开始显示（点击图形）')

    def on_toggle_plan(self):
        if self.btn_plan.isChecked():
            # 规划不依赖邻区库：没导入数据也能点图形手动配主邻关系
            if not self.layer_bindings(require_cgi=False):
                self.btn_plan.setChecked(False)
                QMessageBox.warning(self, '提示',
                                    '工程里还没有可用的矢量图层。\n请先加载工参图层，再开始规划。')
                return
            self._activate(self._plan_tool)
            self.btn_plan.setText('停止规划')
            if not self._store_ready():
                self._say('未导入邻区数据，仍可手动规划；「与现网」列显示为「未核对」。')
        else:
            self._deactivate()
            self.btn_plan.setText('开始规划（先点主小区，再点邻区）')

    def _activate(self, tool):
        if self.canvas is None or tool is None:
            return
        # setMapTool 会自动停用上一个工具；先记下目标，on_tool_deactivated 才能区分
        # “切到另一个工具”和“整个退出点选模式”。
        self._active_tool = tool
        self.canvas.setMapTool(tool)      # 提示文字由 on_tool_activated 写到对应页签

    def _deactivate(self):
        if self.canvas is None:
            return
        tool = self._active_tool
        self._active_tool = None
        if tool is not None:
            try:
                self.canvas.unsetMapTool(tool)
            except (AttributeError, RuntimeError):
                pass
        self.on_clear()

    def on_right_click(self, tool):
        if isinstance(tool, NeighborPlanTool) and tool.mains:
            tool.cancel_current()
        else:
            self.on_clear()
            self._say('已清除当前选择。')

    def on_tool_activated(self, tool):
        if isinstance(tool, NeighborShowTool):
            self.lbl_show.setText('邻区显示：点击小区图形查看邻区拉线，右键清除。')
        else:
            self.lbl_plan.setText('邻区规划：先点主小区，再点邻区；右键取消当前这一次。')

    def on_tool_deactivated(self, tool):
        if tool is self._active_tool:          # 真的退出，而不是切换到另一个工具
            self.btn_show.setChecked(False)
            self.btn_show.setText('开始显示（点击图形）')
            self.btn_plan.setChecked(False)
            self.btn_plan.setText('开始规划（先点主小区，再点邻区）')
            self._active_tool = None

    def _say(self, text):
        """按当前在用的工具决定提示写在哪一页（切页时也不会串）。"""
        tool = self._active_tool
        if isinstance(tool, NeighborPlanTool):
            self.lbl_plan.setText(text)
        elif isinstance(tool, NeighborShowTool):
            self.lbl_show.setText(text)
        elif self.tabs.currentIndex() == 2:
            self.lbl_plan.setText(text)
        else:
            self.lbl_show.setText(text)

    # ============================ 生命周期 ============================
    def showEvent(self, event):
        super().showEvent(event)
        self._refresh_layer_table()

    def closeEvent(self, event):
        self._deactivate()
        try:
            project = QgsProject.instance()
            project.layersAdded.disconnect(self._refresh_layer_table)
            project.layersRemoved.disconnect(self._refresh_layer_table)
        except (TypeError, RuntimeError):
            pass
        if self.store is not None:
            self.store.close()
        event.accept()
