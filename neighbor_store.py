# -*- coding: utf-8 -*-
"""邻区对数据库：把「主小区 CGI / 邻区 CGI」表导入本地 SQLite，供地图工具毫秒级查询。

设计要点：
- 只存归一化后的 CGI（去空白、转大写），原始值不保留，避免同一 CGI 因大小写/空格对不上；
- (main, nbr) 建唯一索引，主、邻两列各建索引，正查（本小区的邻区）与反查（谁配了本小区）都是索引扫描；
- 建库写临时文件再原子替换，中途取消不会留下半个库；
- 数据放在源文件同目录，源文件在 OneDrive 等同步盘时改放 QGIS 本地缓存，避免大文件被反复上传。
"""
import os
import re
import time
import sqlite3

from qgis.core import Qgis, QgsApplication, QgsMessageLog

INDEX_EXT = '.nbr.sqlite'
_SYNC_HINTS = ('onedrive', 'dropbox', 'googledrive', 'icloud', '坚果云', 'nutstore')

_CREATE_PAIRS = ('CREATE TABLE pairs ('
                 'main TEXT NOT NULL, nbr TEXT NOT NULL, '
                 'PRIMARY KEY (main, nbr)) WITHOUT ROWID')
_CREATE_META = 'CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT)'
_SELECT_NBR = 'SELECT nbr FROM pairs WHERE main = ? ORDER BY nbr'
_SELECT_MAIN = 'SELECT main FROM pairs WHERE nbr = ? ORDER BY main'
_SELECT_ONE = 'SELECT 1 FROM pairs WHERE main = ? AND nbr = ? LIMIT 1'


class IndexCancelled(Exception):
    """用户在进度条里取消了建库。"""


def normalize_cgi(value):
    """CGI 归一化：去所有空白并转大写；空值返回空串。"""
    if value is None:
        return ''
    return re.sub(r'\s+', '', str(value)).strip().upper()


def _is_sync_dir(folder):
    low = folder.lower()
    return any(h in low for h in _SYNC_HINTS)


def _cache_dir():
    try:
        base = QgsApplication.qgisSettingsDirPath()
        path = os.path.join(base, 'shape_layer_tools_cache')
        if not os.path.isdir(path):
            os.makedirs(path)
        return path
    except (OSError, RuntimeError) as exc:
        QgsMessageLog.logMessage('创建缓存目录失败: %s' % exc,
                                 'Shape_Layer_Tools', Qgis.MessageLevel.Warning)
        return ''


def _source_path(path):
    """库文件路径：优先与数据同目录（非同步盘），否则 QGIS 缓存目录。"""
    if not path:
        return ''
    path = os.path.abspath(path)
    folder = os.path.dirname(path)
    if os.path.isdir(folder) and os.access(folder, os.W_OK) and not _is_sync_dir(folder):
        return os.path.splitext(path)[0] + INDEX_EXT
    cache = _cache_dir()
    if not cache:
        return ''
    key = re.sub(r'[^0-9A-Za-z._-]', '_', os.path.basename(path))[:60]
    return os.path.join(cache, key + INDEX_EXT)


class NeighborStore(object):
    """邻区对读写。未建的库 exists() 为 False，查询返回空列表。"""

    def __init__(self, source_file='', path=None):
        self.source_file = source_file or ''
        self.path = path or _source_path(self.source_file)
        self._con = None

    # ---------------- 状态 ----------------
    def exists(self):
        return bool(self.path) and os.path.isfile(self.path)

    def _connect(self):
        if self._con is not None:
            return self._con
        if not self.exists():
            return None
        try:
            con = sqlite3.connect(self.path)
            con.execute('PRAGMA query_only = ON')
            self._con = con
        except sqlite3.Error as exc:
            QgsMessageLog.logMessage('打开邻区库失败: %s' % exc,
                                     'Shape_Layer_Tools', Qgis.MessageLevel.Warning)
            return None
        return self._con

    def close(self):
        if self._con is not None:
            try:
                self._con.close()
            except sqlite3.Error:
                pass
            self._con = None

    def meta(self):
        con = self._connect()
        if con is None:
            return {}
        try:
            rows = con.execute('SELECT k, v FROM meta').fetchall()
        except sqlite3.Error:
            return {}
        return dict((str(k), str(v)) for k, v in rows)

    def is_ready(self):
        info = self.meta()
        return bool(info.get('pair_count'))

    # ---------------- 建立 ----------------
    def build(self, rows, main_field, nbr_field, progress=None, cancelled=None):
        """从行字典列表建库。返回 (对数, 主小区数, 邻区数)。

        progress(done, total) 用于进度条；cancelled() 返回 True 时抛 IndexCancelled。
        """
        if not self.path:
            raise RuntimeError('无法确定邻区库位置（源文件目录不可写且缓存目录不可用）。')
        pairs = set()
        main_only = set()
        for row in rows:
            main = normalize_cgi(row.get(main_field))
            nbr = normalize_cgi(row.get(nbr_field))
            if not main or not nbr or main == nbr:
                continue
            pairs.add((main, nbr))
            main_only.add(main)
        if not pairs:
            raise RuntimeError('表里没有有效的「主小区 CGI → 邻区 CGI」行，请检查列是否选对。')

        tmp = self.path + '.tmp'
        if os.path.isfile(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
        con = sqlite3.connect(tmp)
        try:
            con.execute('PRAGMA journal_mode = OFF')
            con.execute('PRAGMA synchronous = OFF')
            con.execute(_CREATE_PAIRS)
            con.execute(_CREATE_META)
            items = sorted(pairs)
            total = len(items)
            buf = []
            for i, (main, nbr) in enumerate(items, 1):
                buf.append((main, nbr))
                if len(buf) >= 5000:
                    con.executemany('INSERT OR IGNORE INTO pairs VALUES (?, ?)', buf)
                    buf = []
                    if progress is not None:
                        progress(i, total)
                    if cancelled is not None and cancelled():
                        raise IndexCancelled()
            if buf:
                con.executemany('INSERT OR IGNORE INTO pairs VALUES (?, ?)', buf)
            con.execute('CREATE INDEX idx_pairs_nbr ON pairs (nbr)')
            nbr_count = len(set(b for _a, b in pairs))
            for k, v in (('pair_count', str(total)),
                         ('main_count', str(len(main_only))),
                         ('nbr_count', str(nbr_count)),
                         ('source_file', os.path.basename(self.source_file)),
                         ('built_at', time.strftime('%Y-%m-%d %H:%M:%S')),
                         ('main_field', str(main_field)),
                         ('nbr_field', str(nbr_field))):
                con.execute('INSERT INTO meta VALUES (?, ?)', (k, v))
            con.commit()
        except Exception:
            con.close()
            for p in (tmp, tmp + '-journal'):
                try:
                    if os.path.isfile(p):
                        os.remove(p)
                except OSError:
                    pass
            raise
        con.close()
        self.close()
        if os.path.isfile(self.path):
            try:
                os.remove(self.path)
            except OSError:
                pass
        os.replace(tmp, self.path)
        return total, len(main_only), nbr_count

    # ---------------- 查询 ----------------
    def _query(self, sql, arg):
        con = self._connect()
        if con is None:
            return []
        try:
            return [str(r[0]) for r in con.execute(sql, (arg,)).fetchall()]
        except sqlite3.Error as exc:
            QgsMessageLog.logMessage('查询邻区库失败: %s' % exc,
                                     'Shape_Layer_Tools', Qgis.MessageLevel.Warning)
            return []

    def neighbors(self, main_cgi):
        """本小区配置的邻区（出邻区）。"""
        key = normalize_cgi(main_cgi)
        return self._query(_SELECT_NBR, key) if key else []

    def reverse(self, nbr_cgi):
        """配置了本小区作为邻区的小区（入邻区）。"""
        key = normalize_cgi(nbr_cgi)
        return self._query(_SELECT_MAIN, key) if key else []

    def has_pair(self, main_cgi, nbr_cgi):
        key_a, key_b = normalize_cgi(main_cgi), normalize_cgi(nbr_cgi)
        if not key_a or not key_b:
            return False
        con = self._connect()
        if con is None:
            return False
        try:
            return con.execute(_SELECT_ONE, (key_a, key_b)).fetchone() is not None
        except sqlite3.Error:
            return False

    def drop(self):
        """删除库文件（忽略失败）。"""
        self.close()
        if not self.path:
            return
        for _ in range(3):
            try:
                if os.path.isfile(self.path):
                    os.remove(self.path)
                return
            except OSError as exc:
                QgsMessageLog.logMessage('删除邻区库失败: %s' % exc,
                                         'Shape_Layer_Tools', Qgis.MessageLevel.Warning)
                time.sleep(0.1)
