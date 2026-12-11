# -*- coding: utf-8 -*-
"""坐标定位：把「经度,纬度」快速定位到地图，并用固定尺寸十字标记。

设计要点：
- 输入的经纬度按 WGS84（EPSG:4326）理解，定位时转换到画布坐标系，
  所以工程用投影坐标系（如 CGCS2000 / UTM）也能对准；
- 标记用 QgsRubberBand 画（十字两条线 + 中心图标），不写图层、不污染工程；
- 十字全长按"米"折算：地理坐标系按纬度换算经向/纬向比例，投影坐标系直接用米；
- 标记与搜索结果的闪烁带互不相干：搜索、闪烁、清空结果都不会动它，
  只有「清除」按钮才移除；
- 标记按画布共享（左侧面板与 Ctrl+F 窗口共用同一份），避免画两套。
"""
import math
import os
import re

from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsGeometry,
    QgsPointXY,
    QgsProject,
    QgsWkbTypes,
)
from qgis.gui import QgsRubberBand
from qgis.PyQt.QtCore import Qt, QSettings
from qgis.PyQt.QtGui import QColor, QIcon, QPainter, QPen, QBrush, QPainterPath
from qgis.PyQt.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
    QColorDialog,
)

from .utils import enum_member, exec_dialog

SETTING_PREFIX = 'excel_shape/coord/'

STYLE_ITEMS = (
    ('circle', '圆点'),
    ('square', '方框'),
    ('diamond', '菱形'),
    ('cross', '十字'),
    ('x', '叉号'),
)
DEFAULT_COLOR = '#e53935'
DEFAULT_STYLE = 'circle'
DEFAULT_WIDTH = 2
DEFAULT_ARM = 50.0          # 十字全长（米）

_ICON_NAMES = {
    'circle': 'ICON_CIRCLE',
    'square': 'ICON_SQUARE',
    'diamond': 'ICON_DIAMOND',
    'cross': 'ICON_CROSS',
    'x': 'ICON_X',
}

# 全角/中文符号统一成解析器认识的写法
_SYMBOL_MAP = {
    '，': ',', '；': ';', '、': ',', '。': '.', '　': ' ',
    'º': '°', '˚': '°', '度': '°',
    '′': "'", '’': "'", '‘': "'", '分': "'",
    '″': '"', '”': '"', '“': '"', '秒': '"',
}
_SPLIT_RE = re.compile(r'[,;]')
_HEMI = {'e': 1.0, 'w': -1.0, 'n': 1.0, 's': -1.0,
         'E': 1.0, 'W': -1.0, 'N': 1.0, 'S': -1.0,
         '东': 1.0, '西': -1.0, '北': 1.0, '南': -1.0}
_NUM_RE = re.compile(r'[-+]?\d+(?:\.\d+)?')
_HEMI_RE = re.compile(r'[EeWwNnSs]|东|西|南|北')

KIND_TEXT = {'decimal': '十进制度', 'dm': '度分', 'dms': '度分秒'}


class CoordError(ValueError):
    """坐标输入不合法（消息可直接展示给用户）。"""


# ------------------------------------------------------------------ 解析

def normalize_coord_text(text):
    out = []
    for ch in str(text or ''):
        out.append(_SYMBOL_MAP.get(ch, ch))
    return ''.join(out).strip()


def _parse_component(part):
    """解析单侧坐标：十进制度 / 度分 / 度分秒，支持 E/W/N/S 方向后缀。"""
    part = part.strip()
    if not part:
        raise CoordError('坐标为空。')
    sign = 1.0
    match = _HEMI_RE.search(part)
    if match:
        sign = _HEMI.get(match.group(0), 1.0)
    numbers = _NUM_RE.findall(part)
    if not numbers:
        raise CoordError('未能从「%s」里识别出数字。' % part)
    try:
        values = [float(n) for n in numbers]
    except ValueError:
        raise CoordError('「%s」里的数字格式不正确。' % part)
    if len(values) > 3:
        raise CoordError('「%s」里的数字太多，请用 度/分/秒 或十进制度。' % part)
    if values[0] < 0:
        sign = -1.0
        values[0] = abs(values[0])
    degrees = values[0]
    kind = 'decimal'
    if len(values) >= 2:
        degrees += values[1] / 60.0
        kind = 'dm'
    if len(values) >= 3:
        degrees += values[2] / 3600.0
        kind = 'dms'
    if values[0] > 180.0 or (len(values) >= 2 and values[1] >= 60.0) or \
            (len(values) >= 3 and values[2] >= 60.0):
        raise CoordError('「%s」的度/分/秒超出范围（分、秒应小于 60）。' % part)
    return sign * degrees, kind


def parse_lonlat(text):
    """把用户输入解析成 (经度, 纬度, 格式类型)。

    支持：103.123456,24.56789 ｜ 103°07'24.4"E,24°34'4.3"N ｜ 103 07 24.4,24 34 4.3
    逗号可用英文或中文（，、；也接受）。
    """
    normalized = normalize_coord_text(text)
    if not normalized:
        raise CoordError('请输入坐标，例如 103.123456,24.56789')
    parts = [p for p in _SPLIT_RE.split(normalized) if p.strip()]
    if len(parts) != 2:
        raise CoordError('请用英文逗号或中文逗号分隔经度和纬度，'
                         '例如 103.123456,24.56789')
    lon, lon_kind = _parse_component(parts[0])
    lat, lat_kind = _parse_component(parts[1])
    if abs(lon) > 180.0 + 1e-6:
        if abs(lat) <= 90.0 + 1e-6:
            raise CoordError('经度 %s 超出 ±180°，可能把纬度写在了前面；'
                             '正确顺序是「经度,纬度」。' % _trim(lon))
        raise CoordError('经度 %s 超出 ±180°。' % _trim(lon))
    if abs(lat) > 90.0 + 1e-6:
        if abs(lon) <= 90.0 + 1e-6:
            raise CoordError('纬度 %s 超出 ±90°，可能把经度写在了前面；'
                             '正确顺序是「经度,纬度」。' % _trim(lat))
        raise CoordError('纬度 %s 超出 ±90°。' % _trim(lat))
    order = {'decimal': 0, 'dm': 1, 'dms': 2}
    kind = lon_kind if order[lon_kind] >= order[lat_kind] else lat_kind
    return lon, lat, kind


def _trim(value):
    return ('%.6f' % value).rstrip('0').rstrip('.')


def describe_input(text):
    """给状态栏用的一句话：格式 + 解析结果。"""
    lon, lat, kind = parse_lonlat(text)
    return '已识别%s：经度 %s，纬度 %s' % (KIND_TEXT.get(kind, kind),
                                    _trim(lon), _trim(lat))


# ------------------------------------------------------------------ 坐标换算

def _is_geographic(crs):
    try:
        return bool(crs is not None and crs.isValid() and crs.isGeographic())
    except (AttributeError, RuntimeError):
        return False


def to_canvas_point(lon, lat, canvas_crs):
    """输入经纬度（WGS84）→ 画布坐标系下的点。"""
    point = QgsPointXY(lon, lat)
    try:
        if canvas_crs is None or not canvas_crs.isValid():
            return point
        source = QgsCoordinateReferenceSystem('EPSG:4326')
        if canvas_crs == source:
            return point
        xform = QgsCoordinateTransform(source, canvas_crs, QgsProject.instance())
        return xform.transform(point)
    except (AttributeError, RuntimeError, TypeError):
        return point


def meters_to_units(meters, crs, point):
    """米 → 画布单位（dx, dy）。地理坐标系按纬度折算经向/纬向。"""
    if not _is_geographic(crs):
        return float(meters), float(meters)
    lat = max(-89.5, min(89.5, point.y()))
    dy = float(meters) / 111132.0
    dx = float(meters) / max(1.0, 111320.0 * math.cos(math.radians(lat)))
    return dx, dy


def read_style():
    """读取标记样式设置（颜色/样式/线宽/十字全长）。"""
    settings = QSettings()
    color = str(settings.value(SETTING_PREFIX + 'color', DEFAULT_COLOR) or DEFAULT_COLOR)
    if not QColor(color).isValid():
        color = DEFAULT_COLOR
    style = str(settings.value(SETTING_PREFIX + 'style', DEFAULT_STYLE) or DEFAULT_STYLE)
    if style not in dict(STYLE_ITEMS):
        style = DEFAULT_STYLE
    try:
        width = int(settings.value(SETTING_PREFIX + 'width', DEFAULT_WIDTH))
    except (TypeError, ValueError):
        width = DEFAULT_WIDTH
    try:
        arm = float(settings.value(SETTING_PREFIX + 'arm', DEFAULT_ARM))
    except (TypeError, ValueError):
        arm = DEFAULT_ARM
    return {
        'color': color,
        'style': style,
        'width': max(1, min(6, width)),
        'arm': max(5.0, min(2000.0, arm)),
        'icon_size': 12,
    }


def save_style(style):
    settings = QSettings()
    settings.setValue(SETTING_PREFIX + 'color', style['color'])
    settings.setValue(SETTING_PREFIX + 'style', style['style'])
    settings.setValue(SETTING_PREFIX + 'width', style['width'])
    settings.setValue(SETTING_PREFIX + 'arm', style['arm'])


def _icon_type(name):
    """QgsRubberBand.IconType 的枚举写法在 3.16 / 3.34+ 不同，逐级兼容。"""
    member = _ICON_NAMES.get(name, 'ICON_CIRCLE')
    try:
        return getattr(QgsRubberBand.IconType, member)
    except AttributeError:
        try:
            return getattr(QgsRubberBand, member)
        except AttributeError:
            return None


def new_band(canvas, is_point):
    """创建橡皮带：Qt5 与 Qt6 的几何类型枚举写法不同，逐级兼容。"""
    try:
        from qgis.core import Qgis
        kind = Qgis.GeometryType.Point if is_point else Qgis.GeometryType.Line
        return QgsRubberBand(canvas, kind)
    except (AttributeError, TypeError, ImportError):
        pass
    name = 'PointGeometry' if is_point else 'LineGeometry'
    value = enum_member(QgsWkbTypes, 'GeometryType', name)
    if value is None:
        return QgsRubberBand(canvas)
    return QgsRubberBand(canvas, value)


# ------------------------------------------------------------------ 画布标记

MAX_MARKS = 50          # 最多同时保留的坐标标记数，超出时丢掉最早的


class CoordMarker(object):
    """画布上的坐标标记（十字 + 中心图标）。

    - 每个定位点各自留一组标记，连续定位多个坐标不会互相清除；
    - 定位只把地图居中（setCenter），保持用户当前的比例尺不变；
    - 只有 clear() 才把全部标记清掉。
    """

    def __init__(self, canvas):
        self.canvas = canvas
        self.point = None            # (lon, lat) 最近一次定位的经纬度
        self._marks = []             # [{'lonlat': (lon, lat), 'bands': [...]}]
        self._bands = []             # 最近一次定位的橡皮带（便于单独操作）
        self._style = None

    def is_visible(self):
        return bool(self._marks)

    def count(self):
        return len(self._marks)

    def clear(self):
        for mark in self._marks:
            self._remove_bands(mark['bands'])
        self._marks = []
        self._bands = []
        self.point = None
        self._style = None
        try:
            self.canvas.refresh()
        except (AttributeError, RuntimeError):
            pass

    def show(self, lon, lat, style=None):
        """定位并追加一组标记（不清除之前的标记），返回是否成功。"""
        style = style or read_style()
        try:
            canvas_crs = self.canvas.mapSettings().destinationCrs()
        except (AttributeError, RuntimeError):
            return False
        point = to_canvas_point(lon, lat, canvas_crs)
        bands = self._draw(point, style, canvas_crs)
        if not bands:
            return False
        self._marks.append({'lonlat': (lon, lat), 'bands': bands})
        self._bands = bands
        self.point = (lon, lat)
        while len(self._marks) > MAX_MARKS:
            oldest = self._marks.pop(0)
            self._remove_bands(oldest['bands'])
        self.center(point)
        return True

    def redraw(self, style=None):
        """按当前样式重画全部标记（不移动视野）。"""
        if not self._marks:
            return False
        style = style or read_style()
        try:
            canvas_crs = self.canvas.mapSettings().destinationCrs()
        except (AttributeError, RuntimeError):
            return False
        lonlats = [mark['lonlat'] for mark in self._marks]
        for mark in self._marks:
            self._remove_bands(mark['bands'])
        self._marks = []
        for lon, lat in lonlats:
            bands = self._draw(to_canvas_point(lon, lat, canvas_crs), style, canvas_crs)
            self._marks.append({'lonlat': (lon, lat), 'bands': bands})
        self._bands = self._marks[-1]['bands'] if self._marks else []
        return True

    def _draw(self, point, style, canvas_crs):
        """画一个坐标点的十字 + 中心图标，返回这组橡皮带。"""
        half_x, half_y = meters_to_units(style['arm'] / 2.0, canvas_crs, point)
        color = QColor(style['color'])
        bands = []

        # 十字：横竖各一条线，全长 = style['arm'] 米
        try:
            cross = new_band(self.canvas, False)
            cross.setColor(color)
            cross.setWidth(style['width'])
            cross.setFillColor(QColor(0, 0, 0, 0))
            cross.addGeometry(QgsGeometry.fromPolylineXY([
                QgsPointXY(point.x() - half_x, point.y()),
                QgsPointXY(point.x() + half_x, point.y())]), None)
            cross.addGeometry(QgsGeometry.fromPolylineXY([
                QgsPointXY(point.x(), point.y() - half_y),
                QgsPointXY(point.x(), point.y() + half_y)]), None)
            cross.show()
            bands.append(cross)
        except (AttributeError, RuntimeError, TypeError):
            return []

        # 中心图标（固定像素大小，不随缩放变形）
        try:
            icon_band = new_band(self.canvas, True)
            icon_band.setColor(color)
            icon = _icon_type(style['style'])
            if icon is not None:
                icon_band.setIcon(icon)
                try:
                    icon_band.setIconSize(style.get('icon_size', 12))
                except AttributeError:
                    pass
            else:
                icon_band.setWidth(max(5, style['width'] + 3))
            icon_band.addGeometry(QgsGeometry.fromPointXY(point), None)
            icon_band.show()
            bands.append(icon_band)
        except (AttributeError, RuntimeError, TypeError):
            pass

        self._style = style
        return bands

    def _remove_bands(self, bands):
        for band in bands:
            try:
                scene = self.canvas.scene()
                if scene is not None:
                    scene.removeItem(band)
            except (AttributeError, RuntimeError):
                pass
            try:
                band.reset()
            except (AttributeError, RuntimeError):
                pass

    def center(self, point):
        """只把地图平移到该点，缩放比例保持不变（用户视角不被打断）。"""
        try:
            self.canvas.setCenter(point)
            self.canvas.refresh()
        except (AttributeError, RuntimeError, TypeError):
            pass


_MARKERS = {}


def marker_for(canvas):
    """同一个画布共用一个标记，避免左侧面板和搜索窗口各画一套。"""
    marker = _MARKERS.get(canvas)
    if marker is None:
        marker = CoordMarker(canvas)
        _MARKERS[canvas] = marker
    return marker


def clear_for_canvas(canvas):
    marker = _MARKERS.get(canvas)
    if marker is not None:
        marker.clear()


# ------------------------------------------------------------------ 设置界面

class ColorSwatch(QPushButton):
    """色块按钮：点击弹 QColorDialog。"""

    def __init__(self, color, parent=None):
        super().__init__(parent)
        self._color = QColor(color)
        self.setToolTip('点击选择颜色')
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(24)
        self.setMinimumWidth(0)
        self.setMaximumWidth(150)
        self.clicked.connect(self._pick)
        self._refresh()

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
        picked = QColorDialog.getColor(self._color, self, '选择坐标标记颜色')
        if picked.isValid():
            self.setColor(picked)


class MarkerPreview(QWidget):
    """设置对话框里的即时预览：十字比例 + 中心图标样式。"""

    def __init__(self, dialog, parent=None):
        super().__init__(parent)
        self._dialog = dialog
        self.setFixedSize(150, 150)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = self.rect()
        painter.fillRect(rect, QColor('#fbfcfd'))
        painter.setPen(QPen(QColor('#dde3e9'), 1))
        painter.drawRoundedRect(rect.adjusted(0, 0, -1, -1), 4, 4)

        cx, cy = rect.width() / 2.0, rect.height() / 2.0
        radius = min(rect.width(), rect.height()) / 2.0 - 18
        painter.setPen(QPen(QColor('#e3e8ee'), 1, Qt.PenStyle.DashLine))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(int(cx - radius), int(cy - radius),
                            int(radius * 2), int(radius * 2))

        color = self._dialog.preview_color()
        width = self._dialog.preview_width()
        style = self._dialog.preview_style()
        half = radius * 0.62
        painter.setPen(QPen(color, width))
        painter.drawLine(int(cx - half), int(cy), int(cx + half), int(cy))
        painter.drawLine(int(cx), int(cy - half), int(cx), int(cy + half))

        painter.setPen(QPen(color, max(1, width)))
        if style == 'cross':
            painter.drawLine(int(cx - 7), int(cy - 7), int(cx + 7), int(cy + 7))
            painter.drawLine(int(cx - 7), int(cy + 7), int(cx + 7), int(cy - 7))
        elif style == 'square':
            painter.setBrush(QBrush(color))
            painter.drawRect(int(cx - 5), int(cy - 5), 10, 10)
        elif style == 'diamond':
            path = QPainterPath()
            path.moveTo(cx, cy - 7)
            path.lineTo(cx + 7, cy)
            path.lineTo(cx, cy + 7)
            path.lineTo(cx - 7, cy)
            path.closeSubpath()
            painter.setBrush(QBrush(color))
            painter.drawPath(path)
        else:
            painter.setBrush(QBrush(color))
            painter.drawEllipse(int(cx - 5), int(cy - 5), 10, 10)
        painter.end()


class CoordStyleDialog(QDialog):
    """坐标标记设置：颜色、样式、线宽、十字全长。"""

    def __init__(self, style=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle('坐标标记设置')
        self.setMinimumWidth(380)
        self._style = dict(style or read_style())
        self._build_ui()

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(8)

        body = QHBoxLayout()
        body.setSpacing(12)
        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight |
                               Qt.AlignmentFlag.AlignVCenter)
        form.setSpacing(6)

        self.btn_color = ColorSwatch(self._style['color'])
        self.btn_color.clicked.connect(self._refresh_preview)
        form.addRow('标记颜色', self.btn_color)

        self.cmb_style = QComboBox()
        for key, label in STYLE_ITEMS:
            self.cmb_style.addItem(label, key)
        index = self.cmb_style.findData(self._style['style'])
        self.cmb_style.setCurrentIndex(index if index >= 0 else 0)
        self.cmb_style.currentIndexChanged.connect(self._refresh_preview)
        form.addRow('中心样式', self.cmb_style)

        self.sp_width = QSpinBox()
        self.sp_width.setRange(1, 6)
        self.sp_width.setValue(self._style['width'])
        self.sp_width.setSuffix(' px')
        self.sp_width.valueChanged.connect(self._refresh_preview)
        form.addRow('十字线宽', self.sp_width)

        self.sp_arm = QDoubleSpinBox()
        self.sp_arm.setRange(5.0, 2000.0)
        self.sp_arm.setDecimals(0)
        self.sp_arm.setSingleStep(5.0)
        self.sp_arm.setValue(self._style['arm'])
        self.sp_arm.setSuffix(' 米')
        self.sp_arm.setToolTip('十字横竖各一条，长度都是这个值（默认 50 米）')
        form.addRow('十字全长', self.sp_arm)
        body.addLayout(form, 1)

        side = QVBoxLayout()
        side.setSpacing(4)
        self.preview = MarkerPreview(self)
        side.addWidget(self.preview)
        hint = QLabel('十字按米绘制，随地图缩放；\n中心图标固定像素大小。')
        hint.setStyleSheet('color:#78909c; font-size:11px;')
        side.addWidget(hint)
        side.addStretch(1)
        body.addLayout(side, 0)
        root.addLayout(body, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                                   QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText('确定')
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText('取消')
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

    def _refresh_preview(self, *_args):
        self.preview.update()

    def preview_color(self):
        return QColor(self.btn_color.color_name())

    def preview_width(self):
        return self.sp_width.value()

    def preview_style(self):
        return self.cmb_style.currentData()

    def style(self):
        data = dict(self._style)
        data['color'] = self.btn_color.color_name()
        data['style'] = self.cmb_style.currentData()
        data['width'] = self.sp_width.value()
        data['arm'] = self.sp_arm.value()
        return data


def open_style_dialog(parent):
    """弹出设置界面并保存；返回新的样式（取消时返回 None）。"""
    dialog = CoordStyleDialog(read_style(), parent)
    accepted = exec_dialog(dialog)
    if accepted != QDialog.DialogCode.Accepted:
        return None
    style = dialog.style()
    save_style(style)
    return style


def wrench_icon():
    """设置按钮的扳手图标（缺图标时返回空 QIcon，按钮退回文字）。"""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        'icons', 'icon_wrench.svg')
    return QIcon(path) if os.path.exists(path) else QIcon()
