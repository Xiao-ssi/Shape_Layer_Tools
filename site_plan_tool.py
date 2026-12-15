# -*- coding: utf-8 -*-
"""站点规划：在地图上点位置 → 填站点/扇区参数 → 自动生成扇区图形。

设计要点：
- 只用一个「站点规划」多边形图层承载所有站点，每个扇区一个要素，便于按扇区选色/导出；
- 几何按方位角 + 覆盖半径生成楔形；地理坐标系用椭球投影（QgsDistanceArea），
  投影坐标系用平面极坐标，避免经纬度下半径变成"度"；
- 渲染器按「填充色」字段分类，多个站点、多个颜色都能正确显示；
- 参数（站型/频段/张角/半径/颜色）记在 QSettings，连续建站不用重复填。
"""
import datetime
import math

from qgis.core import (
    QgsFeature,
    QgsGeometry,
    QgsPointXY,
    QgsProject,
    QgsVectorLayer,
    QgsField,
    QgsFields,
    QgsFillSymbol,
    QgsCategorizedSymbolRenderer,
    QgsRendererCategory,
    QgsSingleSymbolRenderer,
    QgsCoordinateTransform,
    QgsDistanceArea,
    Qgis,
    QgsMessageLog,
)
from qgis.gui import QgsMapToolEmitPoint
from qgis.PyQt.QtCore import Qt, QSettings, QRectF, QPointF, QVariant, QTimer
from qgis.PyQt.QtGui import QColor, QPainter, QPen, QPainterPath, QFont
from qgis.PyQt.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QComboBox,
    QSpinBox,
    QDoubleSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QHeaderView,
    QVBoxLayout,
    QWidget,
    QPushButton,
    QColorDialog,
    QMessageBox,
    QAbstractItemView,
)

from .utils import enum_member, exec_dialog, meta_type

LOG_TAG = 'Shape_Layer_Tools'
LAYER_KEY = 'shape_layer_tools/site_plan'
LAYER_NAME = '站点规划'
SETTING_PREFIX = 'excel_shape/site_plan/'

SITE_TYPES = ('宏站', '微站', '室分')
BANDS = ('5G-700M(n28)', '5G-2.6G(n41)', '5G-3.5G(n78)', '5G-4.9G(n79)',
         'LTE-900M', 'LTE-1800M', 'LTE-2100M')
# 站型对应的常用覆盖半径（米）与扇区张角（度）
TYPE_RADIUS = {'宏站': 300.0, '微站': 120.0, '室分': 40.0}
TYPE_WIDTH = {'宏站': 65.0, '微站': 90.0, '室分': 360.0}
# 扇区默认配色（按序号循环），柔和且互相区分度高
PALETTE = ('#4c8bf5', '#46b17b', '#e8a33d', '#b86bcc',
           '#e05c5c', '#3fb8bd', '#8f9a3f', '#d4778f')

FIELD_DEFS = (
    ('站点名称', QVariant.String),
    ('CGI', QVariant.String),
    ('站型', QVariant.String),
    ('频段', QVariant.String),
    ('扇区数量', QVariant.Int),
    ('扇区序号', QVariant.Int),
    ('小区名称', QVariant.String),
    ('方向角', QVariant.Double),
    ('扇区张角', QVariant.Double),
    ('覆盖半径_米', QVariant.Double),
    ('填充色', QVariant.String),
    ('描边色', QVariant.String),
    ('创建时间', QVariant.String),
)
FIELD_FILL = '填充色'
FIELD_STROKE = '描边色'


# ----------------------------------------------------------------- 参数与几何

def default_azimuths(count):
    """均分方向角：3 扇区 → 60/180/300，2 扇区 → 90/270，1 扇区 → 0。"""
    count = max(1, int(count))
    if count == 1:
        return [0.0]
    step = 360.0 / count
    return [round((step / 2.0 + step * i) % 360.0, 1) for i in range(count)]


def _plane_project(center, dist, az_rad):
    """平面极坐标推进：方位角 0=正北（+y），顺时针。"""
    return QgsPointXY(center.x() + dist * math.sin(az_rad),
                      center.y() + dist * math.cos(az_rad))


def make_projector(crs):
    """返回 (推进函数, 是否地理坐标系)。

    地理坐标系必须走椭球计算，否则"300 米"会变成"300 度"；
    投影坐标系直接用平面极坐标即可，精度足够且更快。
    """
    geographic = False
    try:
        geographic = bool(crs.isValid() and crs.isGeographic())
    except (AttributeError, RuntimeError):
        geographic = False
    if not geographic:
        return _plane_project, False

    da = QgsDistanceArea()
    try:
        da.setSourceCrs(crs, QgsProject.instance().transformContext())
        da.setEllipsoid('WGS84')
    except (AttributeError, RuntimeError, TypeError):
        return _plane_project, False

    def project(center, dist, az_rad):
        try:
            return da.computeSpheroidProject(center, dist, az_rad)
        except (AttributeError, RuntimeError, TypeError):
            return _plane_project(center, dist, az_rad)

    return project, True


def sector_geometry(center, radius, azimuth, width, project):
    """生成一个扇区面：中心点 + 弧上采样点 + 回到中心。

    360°（室分全向）走整圆，不把中心点塞进环里，避免出现重合顶点。
    """
    radius = max(float(radius), 0.01)
    width = min(max(float(width), 1.0), 360.0)
    if width >= 359.9:
        steps = 36
        ring = [project(center, radius, math.radians(360.0 * i / steps))
                for i in range(steps)]
        ring.append(QgsPointXY(ring[0]))
        return QgsGeometry.fromPolygonXY([ring])
    half = width / 2.0
    steps = max(2, int(math.ceil(width / 10.0)))
    ring = [QgsPointXY(center)]
    for i in range(steps + 1):
        az = math.radians(azimuth - half + width * i / steps)
        ring.append(project(center, radius, az))
    ring.append(QgsPointXY(center))
    return QgsGeometry.fromPolygonXY([ring])


def _fmt_coord(point, crs):
    try:
        if crs is not None and crs.isValid() and crs.isGeographic():
            return '%.6f, %.6f' % (point.y(), point.x())
    except (AttributeError, RuntimeError):
        pass
    return '%.2f, %.2f' % (point.x(), point.y())


# ----------------------------------------------------------------- 站点规格

class SiteSpec(object):
    """一次建站的全部输入。cells = [(小区名, 方向角, 填充色), ...]。"""

    __slots__ = ('name', 'cgi', 'site_type', 'band', 'width', 'radius',
                 'stroke', 'alpha', 'cells')

    def __init__(self, name, cgi, site_type, band, width, radius,
                 stroke, alpha, cells):
        self.name = (name or '').strip()
        self.cgi = (cgi or '').strip()
        self.site_type = site_type or SITE_TYPES[0]
        self.band = (band or '').strip()
        self.width = float(width)
        self.radius = float(radius)
        self.stroke = stroke or '#37474f'
        self.alpha = int(alpha)
        self.cells = list(cells)

    @property
    def count(self):
        return len(self.cells)

    def cell_name(self, index):
        raw = (self.cells[index][0] or '').strip()
        if raw:
            return raw
        if self.count == 1:
            return self.name
        return '%s-%d' % (self.name, index + 1)

    def rows(self, created_at=''):
        """展开成"每扇区一行"的属性表，供写要素使用。"""
        out = []
        for i in range(self.count):
            _, az, fill = self.cells[i]
            out.append({
                '站点名称': self.name,
                'CGI': self.cgi,
                '站型': self.site_type,
                '频段': self.band,
                '扇区数量': self.count,
                '扇区序号': i + 1,
                '小区名称': self.cell_name(i),
                '方向角': float(az),
                '扇区张角': float(self.width),
                '覆盖半径_米': float(self.radius),
                FIELD_FILL: fill or PALETTE[i % len(PALETTE)],
                FIELD_STROKE: self.stroke,
                '创建时间': created_at,
            })
        return out


# ----------------------------------------------------------------- 图层

def _fields():
    fields = QgsFields()
    for name, vtype in FIELD_DEFS:
        fields.append(QgsField(name, meta_type(vtype)))
    return fields


def unique_layer_name(base=LAYER_NAME):
    existing = set()
    try:
        for ly in QgsProject.instance().mapLayers().values():
            existing.add(ly.name())
    except (AttributeError, RuntimeError):
        pass
    if base not in existing:
        return base
    i = 2
    while ('%s-%d' % (base, i)) in existing:
        i += 1
    return '%s-%d' % (base, i)


def create_plan_layer(crs=None):
    """创建（并加入工程）承载站点扇区的内存图层。"""
    crs_text = ''
    try:
        if crs is not None and crs.isValid():
            crs_text = crs.authid()
    except (AttributeError, RuntimeError):
        crs_text = ''
    uri = 'Polygon' + ('?crs=%s' % crs_text if crs_text else '')
    layer = QgsVectorLayer(uri, unique_layer_name(), 'memory')
    if not layer.isValid():                     # 极端情况下退回无 CRS 图层
        layer = QgsVectorLayer('Polygon', unique_layer_name(), 'memory')
    layer.dataProvider().addAttributes(_fields())
    layer.updateFields()
    try:
        layer.setCustomProperty(LAYER_KEY, '1')
    except (AttributeError, RuntimeError):
        pass
    QgsProject.instance().addMapLayer(layer)
    return layer


def find_plan_layer():
    """找工程里已有的站点规划图层（靠自定义属性标记，不依赖图层名）。"""
    try:
        for lyr in QgsProject.instance().mapLayers().values():
            if not isinstance(lyr, QgsVectorLayer):
                continue
            try:
                if lyr.customProperty(LAYER_KEY) == '1':
                    return lyr
            except (AttributeError, RuntimeError):
                continue
    except (AttributeError, RuntimeError):
        pass
    return None


def cgi_exists(layer, cgi):
    """规划图层里是否已有同一 CGI（防止重复建站）。"""
    if layer is None:
        return False
    try:
        idx = layer.fields().indexFromName('CGI')
        if idx < 0:
            return False
        for feat in layer.getFeatures():
            if str(feat['CGI'] or '').strip() == cgi:
                return True
    except (AttributeError, RuntimeError, KeyError, TypeError):
        return False
    return False


def add_site(layer, spec, center, project):
    """把一次建站写入图层，返回写入的要素数。"""
    feats = []
    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    fields = layer.fields()
    for row in spec.rows(now):
        geom = sector_geometry(center, spec.radius, row['方向角'],
                               spec.width, project)
        if geom is None or geom.isEmpty():
            continue
        feat = QgsFeature(fields)
        feat.setGeometry(geom)
        for key, value in row.items():
            idx = fields.indexFromName(key)
            if idx >= 0:
                feat.setAttribute(idx, value)
        feats.append(feat)
    if not feats:
        return 0
    try:
        if layer.isEditable():
            for feat in feats:
                layer.addFeature(feat)
        else:
            layer.dataProvider().addFeatures(feats)
            layer.updateExtents()
            layer.triggerRepaint()
    except (AttributeError, RuntimeError):
        return 0
    return len(feats)


def symbol_props(fill, stroke, alpha=100):
    """填充半透明、描边保持不透明，扇区边界始终看得清。"""
    percent = int(max(0, min(100, int(alpha))))
    return {'color': fill,
            'color_alpha': str(percent * 255 // 100),
            'outline_color': stroke,
            'outline_width': '0.5'}


def apply_sector_renderer(layer, alpha=45):
    """按「填充色」分类渲染：多站多色都能显示；描边色取字段里最新的一笔。"""
    if layer is None:
        return
    stroke = '#37474f'
    fills = []
    try:
        idx_fill = layer.fields().indexFromName(FIELD_FILL)
        idx_stroke = layer.fields().indexFromName(FIELD_STROKE)
        if idx_fill >= 0:
            for value in sorted(layer.uniqueValues(idx_fill), key=str):
                text = str(value or '').strip()
                if text and QColor(text).isValid() and text not in fills:
                    fills.append(text)
        if idx_stroke >= 0:
            for value in sorted(layer.uniqueValues(idx_stroke), key=str):
                text = str(value or '').strip()
                if text and QColor(text).isValid():
                    stroke = text
                    break
    except (AttributeError, RuntimeError, TypeError):
        fills = []

    percent = min(max(float(alpha), 5.0), 100.0)
    if fills:
        cats = []
        for fill in fills:
            sym = QgsFillSymbol.createSimple(symbol_props(fill, stroke, percent))
            cats.append(QgsRendererCategory(fill, sym, fill))
        renderer = QgsCategorizedSymbolRenderer(FIELD_FILL, cats)
    else:
        sym = QgsFillSymbol.createSimple(symbol_props('#4c8bf5', stroke, percent))
        renderer = QgsSingleSymbolRenderer(sym)
    try:
        layer.setRenderer(renderer)
        layer.triggerRepaint()
    except (AttributeError, RuntimeError):
        pass
    apply_labels(layer)


def apply_labels(layer):
    """给每个扇区打「小区名称」标签；版本差异大，失败直接跳过。"""
    try:
        from qgis.core import (QgsPalLayerSettings, QgsTextFormat,
                               QgsVectorLayerSimpleLabeling)
    except ImportError:
        return
    try:
        settings = QgsPalLayerSettings()
        settings.fieldName = '小区名称'
        fmt = QgsTextFormat()
        fmt.setSize(7)
        fmt.setColor(QColor('#263238'))
        try:
            fmt.buffer().setEnabled(True)
            fmt.buffer().setSize(0.8)
            fmt.buffer().setColor(QColor(255, 255, 255, 200))
        except (AttributeError, RuntimeError):
            pass
        settings.setFormat(fmt)
        # Qt6 只保留作用域枚举，用动态取成员兼容两代写法
        placement = enum_member(QgsPalLayerSettings, 'Placement', 'Horizontal')
        if placement is not None:
            settings.placement = placement
        layer.setLabeling(QgsVectorLayerSimpleLabeling(settings))
        layer.setLabelsEnabled(True)
    except (AttributeError, RuntimeError, TypeError):
        pass


# ----------------------------------------------------------------- 颜色按钮

class ColorButton(QPushButton):
    """色块按钮：点击弹 QColorDialog。"""

    def __init__(self, color, parent=None):
        super().__init__(parent)
        self._color = QColor(color)
        self.setToolTip('点击选择填充色')
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(24)
        self.setMinimumWidth(0)
        self.setMaximumWidth(150)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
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
        r, g, b = self._color.red(), self._color.green(), self._color.blue()
        fg = '#ffffff' if (r * 299 + g * 587 + b * 114) / 1000 < 150 else '#222222'
        self.setText('● %s' % self._color.name().upper())
        self.setStyleSheet(
            'QPushButton { background:%s; color:%s; border:1px solid #9aa4ad;'
            ' border-radius:3px; padding:0px 6px; min-width:0px; }'
            % (self._color.name(), fg))

    def _pick(self):
        picked = QColorDialog.getColor(self._color, self, '选择扇区颜色')
        if picked.isValid():
            self.setColor(picked)


# ----------------------------------------------------------------- 预览

class SectorPreview(QWidget):
    """新建站点的实时示意图：扇区张角、方向角、配色的即时反馈。"""

    def __init__(self, dialog, parent=None):
        super().__init__(parent)
        self._dialog = dialog
        self.setFixedSize(212, 232)
        self.setToolTip('预览：北向朝上，方向角顺时针')

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = self.rect()
        painter.fillRect(rect, QColor('#fbfcfd'))
        painter.setPen(QPen(QColor('#dde3e9'), 1))
        painter.drawRoundedRect(QRectF(rect).adjusted(0.5, 0.5, -0.5, -0.5), 4, 4)

        cx = rect.width() / 2.0
        cy = rect.height() / 2.0 + 8
        center = QPointF(cx, cy)
        radius = min(rect.width(), rect.height() - 30) / 2.0 - 18

        # 距离参考圈
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor('#e3e8ee'), 1, Qt.PenStyle.DashLine))
        for k in (0.5, 1.0):
            painter.drawEllipse(center, radius * k, radius * k)
        painter.setPen(QPen(QColor('#eef1f5'), 1))
        painter.drawLine(QPointF(cx - radius, cy), QPointF(cx + radius, cy))
        painter.drawLine(QPointF(cx, cy - radius), QPointF(cx, cy + radius))

        cells, width, stroke, alpha = self._dialog.preview_state()
        disk = QRectF(cx - radius, cy - radius, radius * 2, radius * 2)
        for az, fill in cells:
            color = QColor(fill)
            if not color.isValid():
                color = QColor('#4c8bf5')
            color.setAlphaF(max(0.12, min(alpha / 100.0, 1.0)))

            path = QPainterPath()
            if width >= 359.5:
                path.addEllipse(disk)
            else:
                path.moveTo(center)
                # Qt 角度 0° 在 3 点、逆时针为正；方位角 0° 在 12 点、顺时针为正。
                # 起点取方位角小的一侧（az - 半张角），顺时针扫 width。
                start_angle = 90.0 - (az - width / 2.0)
                path.arcTo(disk, start_angle, -width)
                path.closeSubpath()
            painter.setBrush(color)
            painter.setPen(QPen(QColor(stroke), 1.3))
            painter.drawPath(path)

        # 站点位置与指北
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor('#263238'))
        painter.drawEllipse(center, 3.0, 3.0)
        painter.setBrush(QColor('#ffffff'))
        painter.drawEllipse(center, 1.3, 1.3)

        painter.setPen(QColor('#607d8b'))
        painter.setFont(QFont(self.font().family(), 7))
        painter.drawText(QRectF(cx - 10, 4, 20, 14),
                         Qt.AlignmentFlag.AlignCenter, 'N')
        painter.drawLine(QPointF(cx, 18), QPointF(cx, cy - radius - 2))
        painter.end()


# ----------------------------------------------------------------- 表单

def _required_label(text):
    label = QLabel('%s <span style="color:#d32f2f;">*</span>' % text)
    label.setTextFormat(Qt.TextFormat.RichText)
    return label


class SitePlanDialog(QDialog):
    """新建站点表单：站点信息 + 扇区参数 + 实时预览。"""

    def __init__(self, point, crs, layer=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle('站点规划 · 新建站点')
        self.setMinimumWidth(740)
        self._point = point
        self._crs = crs
        self._layer = layer
        self._settings = QSettings()
        self._spec = None
        self._build_ui()
        self._restore_defaults()
        self._rebuild_rows(force=True)

    # ---------------- UI

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(8)

        info = QLabel('站点位置：%s　（%s）' % (
            _fmt_coord(self._point, self._crs),
            self._crs.description() if self._crs is not None else '未定义坐标系'))
        info.setStyleSheet('QLabel { background:#eef3f8; color:#37474f;'
                           ' border:1px solid #dbe3ea; border-radius:4px;'
                           ' padding:5px 8px; }')
        info.setWordWrap(True)
        root.addWidget(info)

        body = QHBoxLayout()
        body.setSpacing(12)
        left = QVBoxLayout()
        left.setSpacing(8)
        left.addWidget(self._build_site_box())
        left.addWidget(self._build_sector_box())
        left.addWidget(self._build_style_box())
        left.addStretch(1)
        body.addLayout(left, 1)

        right = QVBoxLayout()
        right.setSpacing(6)
        self._preview = SectorPreview(self)
        right.addWidget(self._preview)
        hint = QLabel('北向朝上，方向角按顺时针计算。')
        hint.setStyleSheet('color:#78909c; font-size:11px;')
        hint.setWordWrap(True)
        right.addWidget(hint)
        right.addStretch(1)
        body.addLayout(right, 0)
        root.addLayout(body, 1)

        tip = QLabel('带 <span style="color:#d32f2f;">*</span> 为必填项；'
                     '确认后图形写入同一「站点规划」图层，可继续点击地图创建下一个站点。')
        tip.setTextFormat(Qt.TextFormat.RichText)
        tip.setStyleSheet('color:#607d8b; font-size:11px;')
        tip.setWordWrap(True)
        root.addWidget(tip)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                                   QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText('创建站点')
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText('取消')
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def _build_site_box(self):
        box = QGroupBox('站点信息')
        form = QFormLayout(box)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight |
                               Qt.AlignmentFlag.AlignVCenter)
        form.setSpacing(6)

        self.ed_name = QLineEdit()
        self.ed_name.setPlaceholderText('必填，例如：人民路中心机房')
        form.addRow(_required_label('站点名称'), self.ed_name)

        self.ed_cgi = QLineEdit()
        self.ed_cgi.setPlaceholderText('必填，例如：460-00-1234567')
        form.addRow(_required_label('CGI'), self.ed_cgi)

        self.cmb_type = QComboBox()
        self.cmb_type.addItems(SITE_TYPES)
        form.addRow('站线类型', self.cmb_type)

        self.cmb_band = QComboBox()
        self.cmb_band.setEditable(True)
        self.cmb_band.addItems(BANDS)
        self.cmb_band.setToolTip('可直接输入其他频段名称')
        form.addRow('频段', self.cmb_band)

        self.cmb_type.currentIndexChanged.connect(self._on_type_changed)
        return box

    def _build_sector_box(self):
        box = QGroupBox('扇区参数')
        wrap = QVBoxLayout(box)
        wrap.setSpacing(6)

        grid = QHBoxLayout()
        grid.setSpacing(8)
        self.sp_count = QSpinBox()
        self.sp_count.setRange(1, 12)
        self.sp_count.setValue(3)
        self.sp_count.setSuffix(' 个')
        self.sp_count.setToolTip('每个站点最多 12 个扇区')
        grid.addWidget(QLabel('扇区数量'))
        grid.addWidget(self.sp_count)

        self.sp_width = QDoubleSpinBox()
        self.sp_width.setRange(5.0, 360.0)
        self.sp_width.setDecimals(0)
        self.sp_width.setSingleStep(5.0)
        self.sp_width.setSuffix(' °')
        self.sp_width.setToolTip('单个扇区的张角（波宽）')
        grid.addWidget(QLabel('扇区张角'))
        grid.addWidget(self.sp_width)

        self.sp_radius = QDoubleSpinBox()
        self.sp_radius.setRange(1.0, 20000.0)
        self.sp_radius.setDecimals(0)
        self.sp_radius.setSingleStep(50.0)
        self.sp_radius.setSuffix(' 米')
        grid.addWidget(QLabel('覆盖半径'))
        grid.addWidget(self.sp_radius)
        grid.addStretch(1)
        wrap.addLayout(grid)

        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(['小区名称', '方向角', '填充色'])
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(30)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.AllEditTriggers)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(1, 96)
        self.table.setColumnWidth(2, 118)
        self.table.setFixedHeight(130)
        wrap.addWidget(self.table)

        self.sp_count.valueChanged.connect(self._on_count_changed)
        return box

    def _build_style_box(self):
        box = QGroupBox('显示样式')
        form = QFormLayout(box)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight |
                               Qt.AlignmentFlag.AlignVCenter)
        form.setSpacing(6)
        self.btn_stroke = ColorButton('#37474f')
        form.addRow('扇区描边色', self.btn_stroke)

        self.sp_alpha = QSpinBox()
        self.sp_alpha.setRange(5, 100)
        self.sp_alpha.setValue(45)
        self.sp_alpha.setSuffix(' %')
        self.sp_alpha.setToolTip('填充透明度，值越小越透明，便于叠加在地图上')
        form.addRow('填充不透明度', self.sp_alpha)

        self.sp_alpha.valueChanged.connect(lambda _v: self._refresh_preview())
        return box

    # ---------------- 默认值 / 联动

    def _restore_defaults(self):
        settings = self._settings

        def get(key, default):
            return settings.value(SETTING_PREFIX + key, default)

        site_type = str(get('type', SITE_TYPES[0]) or SITE_TYPES[0])
        idx = self.cmb_type.findText(site_type)
        self.cmb_type.setCurrentIndex(idx if idx >= 0 else 0)
        band = str(get('band', BANDS[0]) or BANDS[0])
        if band and self.cmb_band.findText(band) < 0:
            self.cmb_band.addItem(band)
        self.cmb_band.setCurrentText(band)
        self.sp_width.setValue(float(get('width', TYPE_WIDTH.get(site_type, 65.0))))
        self.sp_radius.setValue(float(get('radius', TYPE_RADIUS.get(site_type, 300.0))))
        self.sp_alpha.setValue(int(get('alpha', 45)))
        stroke = str(get('stroke', '#37474f') or '#37474f')
        if QColor(stroke).isValid():
            self.btn_stroke.setColor(stroke)
        try:
            self.sp_count.setValue(int(get('count', 3)))
        except (TypeError, ValueError):
            self.sp_count.setValue(3)

    def _on_type_changed(self, _index):
        """切换站型时带出该类型的常用张角/半径（可随后手动改）。"""
        site_type = self.cmb_type.currentText()
        self.sp_width.setValue(TYPE_WIDTH.get(site_type, 65.0))
        self.sp_radius.setValue(TYPE_RADIUS.get(site_type, 300.0))
        if site_type == '室分':
            self.sp_count.setValue(1)
        self._refresh_preview()

    def _on_count_changed(self, _value):
        self._rebuild_rows()

    def _rows_state(self):
        out = []
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            name = item.text() if item is not None else ''
            az_widget = self.table.cellWidget(row, 1)
            az = az_widget.value() if az_widget is not None else 0.0
            color_widget = self.table.cellWidget(row, 2)
            fill = (color_widget.color_name() if color_widget is not None
                    else PALETTE[row % len(PALETTE)])
            out.append((name, az, fill))
        return out

    def _rebuild_rows(self, force=False):
        """数量变化时重建行：小区名沿用，方向角与配色按新数量重新均分。"""
        count = self.sp_count.value()
        old = [] if force else self._rows_state()
        defaults = default_azimuths(count)
        self.table.blockSignals(True)
        # 先清空再重建：避免行数变化时旧行的 cellWidget 残留、错位
        self.table.setRowCount(0)
        self.table.setRowCount(count)
        for i in range(count):
            name = old[i][0] if i < len(old) else ''
            az = defaults[i]
            fill = PALETTE[i % len(PALETTE)]

            item = QTableWidgetItem(name)
            item.setToolTip('留空则自动命名为「站点名称-序号」')
            self.table.setItem(i, 0, item)

            spin = QDoubleSpinBox()
            spin.setRange(0.0, 360.0)
            spin.setDecimals(0)
            spin.setSingleStep(5.0)
            spin.setSuffix(' °')
            spin.setValue(float(az))
            spin.setAlignment(Qt.AlignmentFlag.AlignCenter)
            spin.valueChanged.connect(lambda _v: self._refresh_preview())
            self.table.setCellWidget(i, 1, spin)

            button = ColorButton(fill)
            button.clicked.connect(self._refresh_preview)
            self.table.setCellWidget(i, 2, button)
        self.table.blockSignals(False)
        # 表格高度跟着行数走，避免 3 个扇区时下方留一大片空白
        self.table.setFixedHeight(min(232, max(70, 34 + count * 30)))
        self._refresh_preview()

    def _refresh_preview(self):
        preview = getattr(self, '_preview', None)
        if preview is not None:
            preview.update()

    def created_spec(self):
        """校验通过后保存的规格（accept 时写入）。"""
        return self._spec

    def preview_state(self):
        """预览所需：[(方向角, 填充色)], 张角, 描边色, 不透明度。"""
        cells = [(az, fill) for _name, az, fill in self._rows_state()]
        return cells, self.sp_width.value(), self.btn_stroke.color_name(), \
            self.sp_alpha.value()

    # ---------------- 结果

    def spec(self, created_at=''):
        return SiteSpec(
            self.ed_name.text(), self.ed_cgi.text(),
            self.cmb_type.currentText(), self.cmb_band.currentText().strip(),
            self.sp_width.value(), self.sp_radius.value(),
            self.btn_stroke.color_name(), self.sp_alpha.value(),
            self._rows_state())

    def validate(self):
        """返回错误文本；None 表示校验通过。"""
        if not self.ed_name.text().strip():
            return '请填写「站点名称」。', self.ed_name
        if not self.ed_cgi.text().strip():
            return '请填写「CGI」。', self.ed_cgi
        cgi = self.ed_cgi.text().strip()
        if cgi_exists(self._layer, cgi):
            return '该 CGI 在「站点规划」图层中已存在，请换一个。', self.ed_cgi
        if self.sp_count.value() < 1:
            return '扇区数量至少为 1。', self.sp_count
        if self.sp_radius.value() <= 0:
            return '覆盖半径必须大于 0。', self.sp_radius
        for row in range(self.table.rowCount()):
            widget = self.table.cellWidget(row, 1)
            if widget is None:
                return '扇区参数不完整，请重新设置扇区数量。', self.sp_count
        return None

    def accept(self):
        problem = self.validate()
        if problem is not None:
            text, widget = problem
            QMessageBox.warning(self, '请检查输入', text)
            try:
                widget.setFocus()
                if isinstance(widget, QLineEdit):
                    widget.selectAll()
            except (AttributeError, RuntimeError):
                pass
            return
        spec = self.spec()
        self._settings.setValue(SETTING_PREFIX + 'type', spec.site_type)
        self._settings.setValue(SETTING_PREFIX + 'band', spec.band)
        self._settings.setValue(SETTING_PREFIX + 'width', spec.width)
        self._settings.setValue(SETTING_PREFIX + 'radius', spec.radius)
        self._settings.setValue(SETTING_PREFIX + 'alpha', spec.alpha)
        self._settings.setValue(SETTING_PREFIX + 'stroke', spec.stroke)
        self._settings.setValue(SETTING_PREFIX + 'count', spec.count)
        self._spec = spec
        super().accept()


# ----------------------------------------------------------------- 地图工具

class SitePlanTool(QgsMapToolEmitPoint):
    """左键点位置 → 弹建站表单；右键退出站点规划。

    注意：deactivate() 由 QgsMapCanvas::setMapTool 在 C++ 栈内调用，
    这里绝对不能再去 setMapTool/unsetMapTool（会重入画布工具切换，QGIS 会直接崩），
    只做"通知"，由 runner 延后一轮处理状态。
    """

    def __init__(self, canvas, on_click, on_cancel, on_deactivate=None):
        super().__init__(canvas)
        self.canvas = canvas
        self._on_click = on_click
        self._on_cancel = on_cancel
        self._on_deactivate = on_deactivate

    def activate(self):
        super().activate()
        self.setCursor(Qt.CursorShape.CrossCursor)

    def deactivate(self):
        if self._on_deactivate is not None:
            try:
                self._on_deactivate()
            except (AttributeError, RuntimeError, TypeError):
                pass
        super().deactivate()

    def canvasPressEvent(self, event):
        if event.button() == Qt.MouseButton.RightButton:
            self._on_cancel()
            return
        if event.button() != Qt.MouseButton.LeftButton:
            return
        self._on_click(self.toMapCoordinates(event.pos()))


class SitePlanRunner(object):
    """工具栏入口：管理点选工具、规划图层、连续建站。

    线程/重入说明：QGIS 切地图工具时会同步回调 tool.deactivate()，若在回调里
    再 setMapTool 就会重入 QgsMapCanvas::setMapTool（实测直接导致 QGIS 崩溃退出）。
    所以所有"换工具"的动作都推迟到事件循环下一轮（QTimer.singleShot(0, ...)），
    并用 _starting / _stopping 挡住信号引起的递归调用。
    """

    def __init__(self, iface):
        self.iface = iface
        self.tool = None
        self._prev_tool = None
        self._action = None
        self._busy = False
        self._hinted = False
        self._starting = False
        self._stopping = False

    def attach_action(self, action):
        self._action = action

    def is_active(self):
        try:
            return self.tool is not None and self.iface.mapCanvas().mapTool() is self.tool
        except (AttributeError, RuntimeError):
            return False

    def start(self):
        if self._starting:
            return
        self._starting = True
        try:
            canvas = self.iface.mapCanvas()
            if self.tool is None:
                self.tool = SitePlanTool(canvas, self._on_point, self.stop,
                                         self._tool_deactivated)
            self._sync_action(True)
            if canvas.mapTool() is self.tool:
                return
            self._prev_tool = canvas.mapTool()
            canvas.setMapTool(self.tool)
            self._tip('站点规划已启动：在地图上单击站点位置（右键退出）')
        finally:
            self._starting = False

    def stop(self):
        if self._stopping:
            return
        self._stopping = True
        try:
            canvas = None
            try:
                canvas = self.iface.mapCanvas()
            except (AttributeError, RuntimeError):
                canvas = None
            tool = self.tool
            prev = self._prev_tool
            self._prev_tool = None
            active = False
            if canvas is not None and tool is not None:
                try:
                    active = canvas.mapTool() is tool
                except (AttributeError, RuntimeError):
                    active = False
            self._sync_action(False)
            if canvas is not None and active:
                # 延后一轮再换工具：此刻可能正处在 C++ 的 setMapTool 栈里
                QTimer.singleShot(0, lambda: self._restore_tool(canvas, tool, prev))
            if canvas is not None:
                self._tip('已退出站点规划。')
        finally:
            self._stopping = False

    def _restore_tool(self, canvas, tool, prev):
        """把画布工具还回去；已被别的工具接管就不要抢。"""
        try:
            if canvas.mapTool() is not tool:
                return
            if prev is not None:
                canvas.setMapTool(prev)
            else:
                canvas.unsetMapTool(tool)
        except (AttributeError, RuntimeError):
            pass

    def _tool_deactivated(self):
        """被别的工具顶替（如点了「邻区规划」）：只异步收回按钮，不回切工具。"""
        self._prev_tool = None
        QTimer.singleShot(0, self._deferred_sync_off)

    def _deferred_sync_off(self):
        try:
            self._sync_action(False)
        except (AttributeError, RuntimeError):
            pass

    def _sync_action(self, active):
        action = self._action
        if action is None:
            return
        try:
            if action.isChecked() != active:
                action.blockSignals(True)
                action.setChecked(active)
                action.blockSignals(False)
        except (AttributeError, RuntimeError, TypeError):
            pass

    def _tip(self, text):
        """消息条提示：pushInfo 的参数个数各版本不同（3.16 只吃 2 个），逐级降级。"""
        bar = None
        try:
            bar = self.iface.messageBar()
        except (AttributeError, RuntimeError, TypeError):
            bar = None
        if bar is not None:
            try:
                bar.pushInfo('站点规划', text)      # 旧版：title + text
                return
            except (TypeError, RuntimeError):
                pass
            try:
                bar.pushInfo('站点规划', text, Qgis.MessageLevel.Info)
                return
            except (TypeError, RuntimeError, AttributeError):
                pass
        try:
            QgsMessageLog.logMessage(text, LOG_TAG, Qgis.MessageLevel.Info)
        except (AttributeError, RuntimeError):
            pass

    def _on_point(self, point):
        if self._busy:
            return
        self._busy = True
        # 不在 canvasPressEvent 栈里直接 exec 模态对话框（嵌套事件循环易卡死/崩溃），
        # 推迟到下一轮事件循环再弹窗。
        QTimer.singleShot(0, lambda: self._create_deferred(point))

    def _create_deferred(self, point):
        try:
            self._create_at(point)
        except (AttributeError, RuntimeError, TypeError, ValueError) as err:
            QgsMessageLog.logMessage('创建站点失败: %s' % err, LOG_TAG,
                                     Qgis.MessageLevel.Warning)
            self._warn('创建站点失败：%s' % err)
        finally:
            self._busy = False

    def _parent(self):
        try:
            return self.iface.mainWindow()
        except (AttributeError, RuntimeError):
            return None

    def _warn(self, text):
        """告警框：主窗口可能已销毁（插件卸载中），失败就退回消息条。"""
        try:
            QMessageBox.warning(self._parent(), '站点规划', text)
        except (AttributeError, RuntimeError, TypeError):
            self._tip(text)

    def _create_at(self, point):
        canvas = self.iface.mapCanvas()
        canvas_crs = canvas.mapSettings().destinationCrs()
        layer, target, work_crs = self._ensure_layer(canvas_crs, point)

        dialog = SitePlanDialog(target, work_crs, layer, self._parent())
        accepted = exec_dialog(dialog)
        if accepted != QDialog.DialogCode.Accepted:
            return
        spec = dialog.created_spec()
        if spec is None:
            return
        project, geographic = make_projector(work_crs)
        written = add_site(layer, spec, target, project)
        if written <= 0:
            self._warn('没有写入任何扇区图形，请检查坐标系或参数。')
            return
        apply_sector_renderer(layer, spec.alpha)
        text = '已创建站点「%s」：%d 个扇区。可继续点击地图创建下一个站点。' % (
            spec.name, written)
        if not self._hinted:
            self._hinted = True
            text += '提示：该图层为临时图层，请右键导出为 GPKG 以免关闭工程后丢失。'
        self._tip(text)

    def _ensure_layer(self, canvas_crs, point):
        layer = find_plan_layer()
        if layer is not None:
            target = point
            layer_crs = None
            try:
                layer_crs = layer.crs()
            except (AttributeError, RuntimeError):
                layer_crs = None
            if layer_crs is not None and layer_crs.isValid():
                try:
                    if canvas_crs is not None and canvas_crs.isValid() and \
                            canvas_crs.authid() != layer_crs.authid():
                        transform = QgsCoordinateTransform(
                            canvas_crs, layer_crs, QgsProject.instance())
                        target = transform.transform(point)
                except (AttributeError, RuntimeError, TypeError):
                    target = point
                return layer, target, layer_crs
            return layer, point, canvas_crs
        layer = create_plan_layer(canvas_crs)
        return layer, point, canvas_crs
