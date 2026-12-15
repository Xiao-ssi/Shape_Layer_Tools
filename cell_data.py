# -*- coding: utf-8 -*-
"""小区数据统一读取：把「图层要素」或「表格行」规整成 CellRecord，并做纯数学换算。

只负责取数与几何近似（局部米制平面），不涉及界面，便于离线单元测试。
PCI 规划等分析工具共用本模块，保证各处对「同频 / 距离 / 扇区形状」的理解一致。
"""

import csv
import math

from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsCoordinateTransformContext,
    QgsFeature,
    QgsFeatureRequest,
    QgsField,
    QgsFields,
    QgsGeometry,
    QgsProject,
    QgsVectorFileWriter,
    QgsVectorLayer,
)
from qgis.PyQt.QtCore import QVariant

# 每纬度约 110574 米；赤道处每经度约 111320 米（按参考纬度乘 cos）
M_PER_DEG_LAT = 110574.0
M_PER_DEG_LON = 111320.0

# 字段名猜测提示：先精确匹配，再做包含匹配
FIELD_HINTS = {
    'name': ('小区名称', '小区名', 'CELLNAME', 'CELL_NAME', 'NAME', '名称', '小区'),
    'cgi': ('CGI', '小区CGI', 'CELLID', 'CELL_ID', 'ECI', 'NCI', '小区标识'),
    'pci': ('PCI', 'PHYCELLID', 'PHY_CELL_ID', '物理小区标识', 'PCI号'),
    'band': ('频段', '频点', '频率', 'BAND', 'FREQ', 'ARFCN', '频段号', '载频'),
    'azimuth': ('方位角', '方向角', 'AZIMUTH', 'AZ', '天线方位角', '方向'),
    'radius': ('覆盖半径', '半径', 'RADIUS', '小区半径', '覆盖距离'),
    'lon': ('经度', 'LON', 'LNG', 'LONGITUDE', 'X', '经度(X)'),
    'lat': ('纬度', 'LAT', 'LATITUDE', 'Y', '纬度(Y)'),
}

# 频段别名归一：把 n41 / 2.6GHz / 2600 之类的写法收敛到同一个标识
_BAND_TOKENS = (
    ('N28', '700M'), ('N41', '2.6G'), ('N78', '3.5G'), ('N79', '4.9G'),
    ('2.6G', '2.6G'), ('3.5G', '3.5G'), ('4.9G', '4.9G'),
    ('700M', '700M'), ('900M', '900M'), ('1800M', '1800M'), ('2100M', '2100M'),
)


# ------------------------------------------------------------------ 基础转换

def text(value):
    """统一转字符串：None → ''，12345.0 → '12345'（避免 CGI 等长数字带 .0）。"""
    if value is None:
        return ''
    if isinstance(value, float):
        if abs(value - round(value)) < 1e-9:
            return str(int(round(value)))
        return ('%f' % value).rstrip('0').rstrip('.')
    return str(value).strip()


def to_float(value):
    """宽松转浮点：支持 '103.1'、'103.1米'、103、None。"""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    raw = str(value).strip()
    if not raw:
        return None
    raw = raw.replace('，', '.').replace(',', '.')
    number = ''
    for ch in raw:
        if ch.isdigit() or ch in '+-.':
            number += ch
        elif number:
            break
    try:
        return float(number)
    except ValueError:
        return None


def to_int(value):
    number = to_float(value)
    if number is None:
        return None
    try:
        return int(round(number))
    except (ValueError, OverflowError):
        return None


def normalize_band(value):
    """频段归一：'5G-2.6G(n41)' / 'N41' / '2.6GHz' 都算同一频段。"""
    raw = text(value).upper().replace(' ', '').replace('_', '').replace('－', '-')
    if not raw:
        return ''
    for token in ('MHZ', 'GHZ', '兆', '频段', '频点', '频'):
        raw = raw.replace(token, '')
    for token, canon in _BAND_TOKENS:
        if token in raw:
            return canon
    return raw


def guess_field(headers, kind):
    """按表头猜字段名；找不到返回 ''。"""
    hints = FIELD_HINTS.get(kind, ())
    names = [(h, text(h)) for h in headers if text(h)]
    if not names:
        return ''
    lowered = [hint.lower() for hint in hints]
    for head, label in names:                     # 先精确匹配
        if label.lower() in lowered:
            return head
    for head, label in names:                     # 再包含匹配（跳过单字母提示，避免误伤）
        low = label.lower()
        for hint in lowered:
            if len(hint) > 1 and hint in low:
                return head
    return ''


# ------------------------------------------------------------------ 距离与几何

def haversine(lon1, lat1, lon2, lat2):
    """球面距离（米）。"""
    rlon1, rlat1 = math.radians(lon1), math.radians(lat1)
    rlon2, rlat2 = math.radians(lon2), math.radians(lat2)
    dlon = rlon2 - rlon1
    dlat = rlat2 - rlat1
    a = (math.sin(dlat / 2.0) ** 2
         + math.cos(rlat1) * math.cos(rlat2) * math.sin(dlon / 2.0) ** 2)
    return 2.0 * 6371008.8 * math.asin(min(1.0, math.sqrt(a)))


def local_xy(lon, lat, lon0, lat0):
    """经纬度 → 以 (lon0, lat0) 为原点的局部米制坐标（等距圆柱近似）。"""
    scale = max(math.cos(math.radians(lat0)), 0.02)
    return ((lon - lon0) * M_PER_DEG_LON * scale, (lat - lat0) * M_PER_DEG_LAT)


def to_lonlat(x, y, lon0, lat0):
    """局部米制坐标 → 经纬度（local_xy 的反算）。"""
    scale = max(math.cos(math.radians(lat0)), 0.02)
    return (lon0 + x / (M_PER_DEG_LON * scale), lat0 + y / M_PER_DEG_LAT)


def ring_area(ring):
    """多边形面积（平方，符号表示绕向）。"""
    total = 0.0
    count = len(ring)
    for i in range(count):
        x1, y1 = ring[i]
        x2, y2 = ring[(i + 1) % count]
        total += x1 * y2 - x2 * y1
    return total / 2.0


def ring_centroid(ring):
    """多边形重心；退化时退回顶点平均。"""
    area = ring_area(ring)
    if abs(area) < 1e-9:
        if not ring:
            return (0.0, 0.0)
        return (sum(p[0] for p in ring) / len(ring),
                sum(p[1] for p in ring) / len(ring))
    cx = cy = 0.0
    count = len(ring)
    for i in range(count):
        x1, y1 = ring[i]
        x2, y2 = ring[(i + 1) % count]
        cross = x1 * y2 - x2 * y1
        cx += (x1 + x2) * cross
        cy += (y1 + y2) * cross
    return (cx / (6.0 * area), cy / (6.0 * area))


def ring_bbox(ring):
    xs = [p[0] for p in ring]
    ys = [p[1] for p in ring]
    return (min(xs), min(ys), max(xs), max(ys))


def point_in_ring(point, ring):
    """射线法判断点是否在多边形内。"""
    x, y = point[0], point[1]
    inside = False
    count = len(ring)
    if count < 3:
        return False
    j = count - 1
    for i in range(count):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if (yi > y) != (yj > y):
            try:
                cross = xj + (y - yj) * (xi - xj) / (yj - yi)
            except ZeroDivisionError:
                cross = x
            if x < cross:
                inside = not inside
        j = i
    return inside


def point_segment_distance(point, a, b):
    ax, ay = a
    bx, by = b
    dx, dy = bx - ax, by - ay
    length2 = dx * dx + dy * dy
    if length2 < 1e-12:
        return math.hypot(point[0] - ax, point[1] - ay)
    t = ((point[0] - ax) * dx + (point[1] - ay) * dy) / length2
    t = min(1.0, max(0.0, t))
    return math.hypot(point[0] - (ax + t * dx), point[1] - (ay + t * dy))


def _orient(a, b, c):
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def segments_cross(a, b, c, d):
    """两线段是否相交（含共线重叠的端点判断）。"""
    d1 = _orient(c, d, a)
    d2 = _orient(c, d, b)
    d3 = _orient(a, b, c)
    d4 = _orient(a, b, d)
    if ((d1 > 0) != (d2 > 0)) and ((d3 > 0) != (d4 > 0)):
        return True
    return False


def _segment_distance(a, b, c, d):
    """两线段最短距离（相交时为 0）。"""
    if segments_cross(a, b, c, d):
        return 0.0
    return min(point_segment_distance(a, c, d),
               point_segment_distance(b, c, d),
               point_segment_distance(c, a, b),
               point_segment_distance(d, a, b))


def polygon_distance(ring_a, ring_b):
    """两个多边形的最短距离（米）；相交或包含返回 0。"""
    if not ring_a or not ring_b:
        return float('inf')
    if point_in_ring(ring_a[0], ring_b) or point_in_ring(ring_b[0], ring_a):
        return 0.0
    best = float('inf')
    for i in range(len(ring_a)):
        a = ring_a[i]
        b = ring_a[(i + 1) % len(ring_a)]
        for j in range(len(ring_b)):
            c = ring_b[j]
            d = ring_b[(j + 1) % len(ring_b)]
            dist = _segment_distance(a, b, c, d)
            if dist <= 0.0:
                return 0.0
            if dist < best:
                best = dist
            if best <= 1e-9:
                return 0.0
    return best


def bbox_gap(box_a, box_b):
    """两个包围盒的最短间距（重叠时为 0）。"""
    dx = max(box_a[0] - box_b[2], box_b[0] - box_a[2], 0.0)
    dy = max(box_a[1] - box_b[3], box_b[1] - box_a[3], 0.0)
    return math.hypot(dx, dy)


def bbox_contains(point, box, margin=0.0):
    return (box[0] - margin <= point[0] <= box[2] + margin
            and box[1] - margin <= point[1] <= box[3] + margin)


def sector_ring(cx, cy, radius, azimuth, width=360.0, min_steps=3):
    """局部米制扇区环：方位角 0=正北、顺时针；张角 ≥359.9° 走整圆。"""
    radius = max(float(radius or 0.0), 1.0)
    width = min(max(float(width or 360.0), 1.0), 360.0)
    if width >= 359.9:
        steps = max(36, int(min_steps))
        return [(cx + radius * math.sin(math.radians(360.0 * i / steps)),
                 cy + radius * math.cos(math.radians(360.0 * i / steps)))
                for i in range(steps)]
    steps = max(2, int(math.ceil(width / 10.0)))
    ring = [(cx, cy)]
    for i in range(steps + 1):
        az = math.radians((azimuth or 0.0) - width / 2.0 + width * i / steps)
        ring.append((cx + radius * math.sin(az), cy + radius * math.cos(az)))
    return ring


# ------------------------------------------------------------------ 网格索引

class Grid(object):
    """均匀网格：按平面米制坐标分桶，支持半径查询与近似 k 近邻。"""

    def __init__(self, cell_size):
        self.cell = max(float(cell_size), 1.0)
        self.buckets = {}
        self.count = 0

    @classmethod
    def for_points(cls, points):
        """按点集范围自动选桶大小（平均每桶约 1 个点）。"""
        if not points:
            return cls(1000.0)
        xs = [p[0] for p in points]
        ys = [p[1] for p in points]
        span = max(max(xs) - min(xs), max(ys) - min(ys), 100.0)
        return cls(max(50.0, span / max(math.sqrt(len(points)), 1.0) * 2.0))

    def _key(self, x, y):
        return (int(math.floor(x / self.cell)), int(math.floor(y / self.cell)))

    def add(self, item, x, y):
        self.buckets.setdefault(self._key(x, y), []).append((x, y, item))
        self.count += 1

    def query(self, x, y, radius):
        """返回半径内 [(距离, item)]，按距离升序。"""
        rad = max(float(radius), 0.0)
        if rad <= 0.0:
            return []
        ix0 = int(math.floor((x - rad) / self.cell))
        ix1 = int(math.floor((x + rad) / self.cell))
        iy0 = int(math.floor((y - rad) / self.cell))
        iy1 = int(math.floor((y + rad) / self.cell))
        out = []
        r2 = rad * rad
        buckets = self.buckets
        for ix in range(ix0, ix1 + 1):
            for iy in range(iy0, iy1 + 1):
                for bx, by, item in buckets.get((ix, iy), ()):
                    d2 = (bx - x) ** 2 + (by - y) ** 2
                    if d2 <= r2:
                        out.append((math.sqrt(d2), item))
        out.sort(key=lambda pair: pair[0])
        return out

    def knearest(self, x, y, k):
        """近似 k 近邻：半径倍增直到结果稳定，返回 [(距离, item)]。

        取满全部点或「第 k 近的距离已小于搜索半径减一格」时停止，
        避免点少时半径一路翻倍把格子扫爆（曾导致界面无响应）。
        """
        if k <= 0 or not self.buckets:
            return []
        need = min(k, self.count)
        radius = self.cell
        found = []
        for _ in range(16):
            found = self.query(x, y, radius)
            if len(found) >= need:
                if len(found) >= self.count or found[need - 1][0] <= radius - self.cell:
                    break
            radius *= 2.0
        return found[:k]


# ------------------------------------------------------------------ 记录结构

class CellRecord(object):
    """一个小区（或一个站点）的全部信息，坐标同时保留经纬度与局部米制。"""

    __slots__ = ('layer', 'fid', 'name', 'cgi', 'pci', 'band',
                 'azimuth', 'radius', 'lon', 'lat', 'ring',
                 'x', 'y', 'shape', 'bbox', 'area', 'geom_obj')

    def __init__(self):
        self.layer = None
        self.fid = -1
        self.name = ''
        self.cgi = ''
        self.pci = None
        self.band = ''
        self.azimuth = None
        self.radius = None
        self.lon = 0.0
        self.lat = 0.0
        self.ring = []
        self.x = 0.0
        self.y = 0.0
        self.shape = []
        self.bbox = (0.0, 0.0, 0.0, 0.0)
        self.area = 0.0
        self.geom_obj = None        # 懒建的 QgsGeometry，供给 C++ 距离计算用

    def label(self):
        """界面与导出用的展示名。"""
        if self.name and self.cgi:
            return '%s（%s）' % (self.name, self.cgi)
        return self.name or self.cgi or '要素 %s' % self.fid

    def key(self):
        """图层内唯一标识；表格数据没有图层时用 CGI/名称兜底。"""
        if self.layer is not None and self.fid >= 0:
            try:
                return '%s#%s' % (self.layer.id(), self.fid)
            except (AttributeError, RuntimeError):
                return 'fid#%s' % self.fid
        return 'cgi#%s' % (self.cgi or self.label())


def _field_value(feat, field_name):
    if not field_name:
        return None
    try:
        return feat[field_name]
    except (KeyError, IndexError, TypeError):
        return None


def _to_wgs84(layer):
    """图层坐标系 → WGS84 的转换器；已经是地理坐标系时返回 None（无需转换）。"""
    try:
        crs = layer.crs()
        if not crs.isValid():
            return None
        if crs.isGeographic():
            return None
        target = QgsCoordinateReferenceSystem('EPSG:4326')
        return QgsCoordinateTransform(crs, target, QgsProject.instance().transformContext())
    except (AttributeError, RuntimeError, TypeError):
        return None


def _rings_from_polygons(polygons):
    """[[外环, 内环...], ...] → 外环坐标列表（只要外环，内环不参与距离计算）。"""
    rings = []
    for poly in polygons or []:
        try:
            outer = poly[0] if poly else None
        except (IndexError, TypeError):
            continue
        if not outer or len(outer) < 3:
            continue
        rings.append([(p.x(), p.y()) for p in outer])
    return rings


def _geometry_rings(geom, transform):
    """把要素几何转成 WGS84 的环列表；点/线或无几何返回 []。"""
    if geom is None:
        return []
    try:
        if geom.isEmpty():
            return []
    except (AttributeError, RuntimeError):
        return []
    g = QgsGeometry(geom)
    if transform is not None:
        try:
            g.transform(transform)
        except (AttributeError, RuntimeError, TypeError):
            return []
    # 多面 → 单面 → 逐部件三级兜底。
    # 注意：单面 Polygon 上调用 asMultiPolygon() 会抛 TypeError
    # （"Polygon geometry cannot be converted to a multipolygon"），
    # 只捕 AttributeError / RuntimeError 会让整个读取中断。
    try:
        rings = _rings_from_polygons(g.asMultiPolygon())
    except (AttributeError, RuntimeError, TypeError):
        rings = []
    if rings:
        return rings

    try:
        polygon = g.asPolygon()
    except (AttributeError, RuntimeError, TypeError):
        polygon = []
    rings = _rings_from_polygons([polygon])
    if rings:
        return rings

    # 兜底：曲线多边形、几何集合等异常形态，逐个部件再试一次
    try:
        parts = g.parts()
    except (AttributeError, RuntimeError, TypeError):
        return []
    for part in parts:
        try:
            rings.extend(_rings_from_polygons(part.asMultiPolygon()))
        except (AttributeError, RuntimeError, TypeError):
            pass
        try:
            rings.extend(_rings_from_polygons([part.asPolygon()]))
        except (AttributeError, RuntimeError, TypeError):
            pass
    return rings


def _geometry_point(geom, transform):
    """点几何 → (lon, lat)；不是点则返回 None。"""
    if geom is None:
        return None
    g = QgsGeometry(geom)
    if transform is not None:
        try:
            g.transform(transform)
        except (AttributeError, RuntimeError, TypeError):
            return None
    try:
        p = g.asPoint()
    except (AttributeError, RuntimeError, TypeError):
        return None
    if p is None:
        return None
    try:
        return (p.x(), p.y())
    except (AttributeError, RuntimeError, TypeError):
        return None


def _record_from_values(values, mapping, default_radius):
    """由 {字段名: 值} 造记录（表格与图层共用）。"""
    rec = CellRecord()
    rec.name = text(values.get(mapping.get('name') or ''))
    rec.cgi = text(values.get(mapping.get('cgi') or ''))
    rec.pci = to_int(values.get(mapping.get('pci') or ''))
    rec.band = normalize_band(values.get(mapping.get('band') or ''))
    rec.azimuth = to_float(values.get(mapping.get('azimuth') or ''))
    rec.radius = to_float(values.get(mapping.get('radius') or ''))
    if rec.radius is not None and rec.radius > 0 and rec.radius < 5:
        rec.radius = max(rec.radius, default_radius)      # 明显是公里单位时按默认半径处理
    return rec


def load_from_layer(layer, mapping, default_radius=150.0):
    """从矢量图层读小区：多边形取外环，点取坐标。返回 (记录列表, 跳过数)。"""
    records = []
    skipped = 0
    if layer is None:
        return records, skipped
    try:
        if not layer.isValid():
            return records, skipped
    except (AttributeError, RuntimeError):
        return records, skipped
    transform = _to_wgs84(layer)
    fields = [f.name() for f in layer.fields()]
    keys = ('name', 'cgi', 'pci', 'band', 'azimuth', 'radius')
    for key in keys:
        head = mapping.get(key) or ''
        if head and head not in fields:
            mapping[key] = ''

    try:
        request = QgsFeatureRequest()
        iterator = layer.getFeatures(request)
    except (AttributeError, RuntimeError):
        try:
            iterator = layer.getFeatures()
        except (AttributeError, RuntimeError):
            return records, skipped

    for feat in iterator:
        geom = feat.geometry()
        rings = _geometry_rings(geom, transform)
        values = {}
        for key in keys:
            head = mapping.get(key) or ''
            if head:
                values[head] = _field_value(feat, head)
        rec = _record_from_values(values, mapping, default_radius)
        rec.layer = layer
        rec.fid = feat.id()
        if rings:
            rec.ring = rings[0]
            rec.lon, rec.lat = ring_centroid(rings[0])
        else:
            point = _geometry_point(geom, transform)
            if point is None:
                skipped += 1
                continue
            rec.lon, rec.lat = point
        records.append(rec)
    return records, skipped


def load_from_rows(rows, mapping, default_radius=150.0):
    """从表格行（dict 列表）读小区，需要经度、纬度列。返回 (记录列表, 跳过数)。"""
    records = []
    skipped = 0
    lon_field = mapping.get('lon') or ''
    lat_field = mapping.get('lat') or ''
    if not lon_field or not lat_field:
        return records, skipped
    for row in rows:
        lon = to_float(row.get(lon_field))
        lat = to_float(row.get(lat_field))
        if lon is None or lat is None or not (-180 <= lon <= 180) or not (-90 <= lat <= 90):
            skipped += 1
            continue
        rec = _record_from_values(row, mapping, default_radius)
        rec.lon, rec.lat = lon, lat
        records.append(rec)
    return records, skipped


def prepare(records, default_radius=150.0):
    """把经纬度换算成局部米制并生成扇区/圆面，返回原点 (lon0, lat0)。

    有多边形几何的用几何（顶点换算到米制）；只有坐标的按「方位角 + 覆盖半径」生成扇区，
    没有方位角则生成整圆——这与「制作图层」的图形口径一致。
    """
    if not records:
        return (0.0, 0.0)
    lon0 = sum(r.lon for r in records) / len(records)
    lat0 = sum(r.lat for r in records) / len(records)
    for rec in records:
        rec.x, rec.y = local_xy(rec.lon, rec.lat, lon0, lat0)
        rec.geom_obj = None
        ring = [local_xy(plon, plat, lon0, lat0) for plon, plat in rec.ring] \
            if len(rec.ring) >= 3 else []
        if ring and abs(ring_area(ring)) > 1e-6:
            rec.shape = ring
        else:
            radius = rec.radius if rec.radius and rec.radius > 0 else default_radius
            width = 65.0 if rec.azimuth is not None else 360.0
            rec.shape = sector_ring(rec.x, rec.y, radius, rec.azimuth or 0.0, width)
        rec.bbox = ring_bbox(rec.shape)
        rec.area = abs(ring_area(rec.shape))
    return (lon0, lat0)


# ------------------------------------------------------------------ 表格导出

def _memory_table_rows(layer_name, header, rows):
    layer = None
    for uri in ('None', 'NoGeometry'):
        try:
            layer = QgsVectorLayer(uri, layer_name, 'memory')
        except (AttributeError, RuntimeError):
            layer = None
        if layer is not None and layer.isValid():
            break
    if layer is None or not layer.isValid():
        raise RuntimeError('无法创建内存表（导出需要 QGIS 的 memory provider）。')
    fields = QgsFields()
    for name in header:
        fields.append(_string_field(str(name)))
    layer.dataProvider().addAttributes(fields)
    layer.updateFields()
    feats = []
    for values in rows:
        feat = QgsFeature(layer.fields())
        feat.setAttributes([str(v) if v is not None else '' for v in values])
        feats.append(feat)
    layer.dataProvider().addFeatures(feats)
    return layer


def _string_field(name):
    """建一个文本字段（QGIS 3.34+ 要求传 QMetaType.Type，不能再用 QVariant）。"""
    from .utils import meta_type
    return QgsField(name, meta_type(QVariant.String))


def _cell_value(value):
    """单元格值：空值写空串，数字保持数字，其余转字符串。"""
    if value is None:
        return ''
    if isinstance(value, bool):
        return '是' if value else '否'
    if isinstance(value, (int, float)):
        return value
    return str(value)


def _write_xlsx(path, header, rows):
    """直接用 openpyxl 写 xlsx。

    走 QGIS 的「内存图层 + QgsVectorFileWriter(XLSX)」要经过字段类型、
    driver 与几何转换三层，既慢又容易在不同版本上翻车（如 QgsField 弃用、
    XLSX driver 缺失）。这里只是导出二维表，用 openpyxl 最直接。
    """
    import openpyxl

    book = openpyxl.Workbook(write_only=True)
    sheet = book.create_sheet('Sheet1')
    sheet.append([str(name) for name in header])
    for values in rows:
        sheet.append([_cell_value(value) for value in values])
    try:
        book.save(path)
    except PermissionError:
        raise RuntimeError('无法写入 %s：文件可能正被 Excel 打开，请关闭后重试。'
                           % path) from None
    return path


def write_table(path, layer_name, header, rows):
    """把二维表写成 xlsx 或 csv（按扩展名判断）。"""
    if path.lower().endswith('.csv'):
        with open(path, 'w', newline='', encoding='utf-8-sig') as handle:
            writer = csv.writer(handle)
            writer.writerow(header)
            writer.writerows(rows)
        return path

    try:
        return _write_xlsx(path, header, rows)
    except ImportError:
        pass                     # 没有 openpyxl 时退回 QGIS 的 XLSX driver

    layer = _memory_table_rows(layer_name, header, rows)
    options = QgsVectorFileWriter.SaveVectorOptions()
    options.driverName = 'XLSX'
    options.fileEncoding = 'UTF-8'
    result = QgsVectorFileWriter.writeAsVectorFormatV3(
        layer, path, QgsCoordinateTransformContext(), options)
    error = result[0] if isinstance(result, tuple) else result
    if error != QgsVectorFileWriter.WriterError.NoError:
        raise RuntimeError('写 xlsx 失败（错误码 %s），可改用 CSV 导出。' % error)
    return path
