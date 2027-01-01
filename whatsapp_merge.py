#!/usr/bin/env python3
"""
whatsapp_merge.py - merge WhatsApp (Android) msgstore.db and wa.db snapshots
into a single database that uses the schema of the newest snapshot.

Supported inputs
  * legacy msgstore.db  (flat `messages` table, string JIDs; e.g. 2017-2018)
  * transitional        (2020-2021: legacy `messages` + first normalized side
                         tables such as message_media / receipt_user keyed by
                         the legacy message _id)
  * modern msgstore.db  (normalized `message`/`chat`/`jid`, 2021-2026+)
  * wa.db               (contacts), merged separately with --wa / --wa-out

What it does
  * Messages are de-duplicated by (chat, from_me, key_id).  When the same
    message is in several snapshots, the newest snapshot wins.
  * Chats are identified by the contact's phone-number JID.  LID-addressed
    chats/senders (2024+) are folded into the phone-number JID when any
    snapshot's jid_map knows the mapping, and (unless --no-number-changes)
    1:1 chats of a contact who changed number are folded into the newest
    number, following the "X changed their number" system messages.
  * All messages get new row ids in chronological order (sort_id = _id), so
    the history of a chat reads correctly from the oldest snapshot onwards.
  * Calls (legacy call_logs and modern call_log) are merged the same way.
  * Side tables (media, thumbnails, quotes, links, locations, vCards,
    mentions, reactions/add-ons, receipts, system-message details,
    missed calls, ...) are copied with every row-id reference remapped.
  * Legacy rows are converted to the modern layout, including the Java-
    serialized MediaData blobs (file path, media key, size, dimensions).

The script never prints message content, names or phone numbers; it only
reports counts.  The input databases are opened read-only (immutable).

Usage
  # a folder of dated backups, laid out as
  #   ROOT/WhatsApp_<year-month-date>/{msgstore.db, wa.db, Media/}
  # media paths become WhatsApp_<date>/Media/..., i.e. relative to ROOT
  python3 whatsapp_merge.py --root ROOT --out merged/msgstore.db --wa-out merged/wa.db

  # or single database files; media paths stay Media/...
  python3 whatsapp_merge.py --out merged/msgstore.db databases/msgstore_*.db \
          --wa-out merged/wa.db --wa databases/wa_*.db
"""

import argparse
import os
import re
import sqlite3
import struct
import sys
import time
from collections import Counter, defaultdict

# --------------------------------------------------------------------------
# Java serialization reader (legacy `thumb_image` blobs)
# --------------------------------------------------------------------------


class JavaObject(dict):
    """A deserialized Java object: field name -> value, plus '__class__'."""


class _Block(bytes):
    """Raw block data inside an object annotation."""


class JavaReader:
    PRIM = {'B': '>b', 'C': '>H', 'D': '>d', 'F': '>f', 'I': '>i',
            'J': '>q', 'S': '>h', 'Z': '>?'}

    def __init__(self, data):
        self.b, self.p, self.handles = data, 0, []

    def _read(self, n):
        if self.p + n > len(self.b):
            raise ValueError('unexpected end of stream')
        v = self.b[self.p:self.p + n]
        self.p += n
        return v

    def _u1(self):
        return self._read(1)[0]

    def _u2(self):
        return struct.unpack('>H', self._read(2))[0]

    def _i4(self):
        return struct.unpack('>i', self._read(4))[0]

    def _utf(self):
        return self._read(self._u2()).decode('utf-8', 'replace')

    def _handle(self, obj):
        self.handles.append(obj)
        return len(self.handles) - 1

    def _ref(self):
        return self.handles[self._i4() - 0x7E0000]

    def parse(self):
        if self._read(2) != b'\xac\xed':
            raise ValueError('not a Java serialization stream')
        self._read(2)
        return self._content()

    def _content(self):
        tc = self._u1()
        if tc == 0x70:                      # TC_NULL
            return None
        if tc == 0x71:                      # TC_REFERENCE
            return self._ref()
        if tc == 0x74:                      # TC_STRING
            s = self._utf()
            self._handle(s)
            return s
        if tc == 0x7C:                      # TC_LONGSTRING
            n = struct.unpack('>q', self._read(8))[0]
            s = self._read(n).decode('utf-8', 'replace')
            self._handle(s)
            return s
        if tc == 0x72:                      # TC_CLASSDESC
            self.p -= 1
            return self._classdesc()
        if tc == 0x73:                      # TC_OBJECT
            return self._object()
        if tc == 0x75:                      # TC_ARRAY
            return self._array()
        if tc == 0x77:                      # TC_BLOCKDATA
            return _Block(self._read(self._u1()))
        if tc == 0x7A:                      # TC_BLOCKDATALONG
            return _Block(self._read(self._i4()))
        if tc == 0x7E:                      # TC_ENUM
            self._classdesc()
            h = self._handle(None)
            self.handles[h] = self._content()
            return self.handles[h]
        raise ValueError('unsupported type code 0x%02x' % tc)

    def _classdesc(self):
        tc = self._u1()
        if tc == 0x70:
            return None
        if tc == 0x71:
            return self._ref()
        if tc != 0x72:
            raise ValueError('class descriptor expected')
        desc = {'name': self._utf()}
        self._read(8)                       # serialVersionUID
        self._handle(desc)
        desc['flags'] = self._u1()
        fields = []
        for _ in range(self._u2()):
            t = chr(self._u1())
            name = self._utf()
            if t in 'L[':
                self._content()             # field class name
            fields.append((t, name))
        desc['fields'] = fields
        self._annotation()
        desc['super'] = self._classdesc()
        return desc

    def _annotation(self):
        out = []
        while True:
            if self.p >= len(self.b):
                raise ValueError('unterminated annotation')
            if self.b[self.p] == 0x78:      # TC_ENDBLOCKDATA
                self.p += 1
                return out
            out.append(self._content())

    def _prim(self, t):
        fmt = self.PRIM[t]
        return struct.unpack(fmt, self._read(struct.calcsize(fmt)))[0]

    def _object(self):
        desc = self._classdesc()
        obj = JavaObject()
        obj['__class__'] = desc['name'] if desc else None
        self._handle(obj)
        chain, d = [], desc
        while d:
            chain.append(d)
            d = d['super']
        for d in reversed(chain):
            for t, name in d['fields']:
                obj[name] = self._content() if t in 'L[' else self._prim(t)
            if d['flags'] & 0x01 or d['flags'] & 0x04:   # writeObject / externalizable
                obj.setdefault('__annotation__', []).extend(self._annotation())
        return obj

    def _array(self):
        desc = self._classdesc()
        h = self._handle(None)
        size = self._i4()
        comp = desc['name'][1:] if desc else 'L'
        if comp == 'B':
            val = bytes(self._read(size))
        elif comp in self.PRIM:
            val = [self._prim(comp) for _ in range(size)]
        else:
            val = [self._content() for _ in range(size)]
        self.handles[h] = val
        return val


def java_load(blob):
    """Deserialize a Java blob; returns None if it is not one or is unreadable."""
    if not isinstance(blob, (bytes, bytearray)) or not blob.startswith(b'\xac\xed'):
        return None
    try:
        return JavaReader(bytes(blob)).parse()
    except (ValueError, IndexError, KeyError, struct.error, TypeError):
        return None


def java_list(obj):
    """Elements of a deserialized java.util.ArrayList."""
    if isinstance(obj, JavaObject) and obj.get('__class__') == 'java.util.ArrayList':
        return [x for x in obj.get('__annotation__', []) if not isinstance(x, _Block)]
    if isinstance(obj, JavaObject) and obj.get('__class__') == 'java.util.Collections$SingletonList':
        return [obj.get('element')]
    return []


def java_file_path(obj):
    if isinstance(obj, JavaObject) and obj.get('__class__') == 'java.io.File':
        return obj.get('path')
    return None


def relative_media_path(path):
    """/storage/emulated/0/WhatsApp/Media/... -> Media/... (modern layout)."""
    if not path:
        return path
    i = path.find('/WhatsApp/Media/')
    if i >= 0:
        return path[i + len('/WhatsApp/'):]
    i = path.find('/Media/WhatsApp ')
    if i >= 0:
        return path[i + 1:]
    return path


DATED_FOLDER = re.compile(r'WhatsApp[_-]\d{4}-\d{2}-\d{2}')


def dated_folders(root):
    """Names of the WhatsApp_<date> folders in root that hold a msgstore.db, oldest first."""
    names = [n for n in os.listdir(root) if DATED_FOLDER.fullmatch(n)
             and os.path.isfile(os.path.join(root, n, 'msgstore.db'))]
    return sorted(names, key=lambda n: n[-10:])


def has_pending_wal(path):
    """True if the database has a non-empty write-ahead log, which open_ro() ignores."""
    return os.path.exists(path + '-wal') and os.path.getsize(path + '-wal') > 0


class MediaLocator:
    """Turns `Media/...` into `WhatsApp_<date>/Media/...`, relative to the backup root."""

    def __init__(self, root, folders):
        self.root = root
        self.stats = Counter()
        self.files = {}
        for f in folders:
            base = os.path.join(root, f)
            self.files[f] = {os.path.relpath(os.path.join(d, n), base)
                             for d, _, names in os.walk(os.path.join(base, 'Media')) for n in names}

    def locate(self, folder, path, size):
        """The message's own snapshot folder, unless the file is missing there and another
        snapshot has it under the same name with the same size."""
        if not path or not path.startswith('Media/'):
            return path
        if path in self.files[folder]:
            self.stats['found'] += 1
            return folder + '/' + path
        if size:
            for other in reversed(list(self.files)):     # newest first
                if path in self.files[other]:
                    try:
                        same = os.path.getsize(os.path.join(self.root, other, path)) == size
                    except OSError:                       # e.g. a broken symlink
                        same = False
                    if same:
                        self.stats['found in another snapshot'] += 1
                        return other + '/' + path
        self.stats['file missing'] += 1
        return folder + '/' + path


def is_jpeg(blob):
    return isinstance(blob, (bytes, bytearray)) and blob[:2] == b'\xff\xd8'


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

FTS_SHADOW = ('_content', '_segdir', '_segments', '_docsize', '_stat',
              '_data', '_idx', '_config')
SKIP_TABLES = {'sqlite_sequence', 'backup_changes', 'android_metadata'}
NOT_COPIED = {'receipt_orphaned'}        # receipts of messages that no longer exist
MEDIA_TYPES = {1, 2, 3, 9, 13, 20, 23, 25, 26, 28, 29, 42, 43, 82}

ID_REF_TABLES = {                        # column -> table whose _id it references
    'vcard_row_id': 'message_vcard',
    'message_media_interactive_annotation_row_id': 'message_media_interactive_annotation',
    'message_poll_option_id': 'message_poll_option',
    'call_logs_row_id': 'missed_call_logs',
    'composition_row_id': 'composition',
}
FIRST_TABLES = ['message_vcard', 'message_media_interactive_annotation',
                'message_poll_option', 'missed_call_logs']


def open_ro(path):
    con = sqlite3.connect('file:%s?immutable=1' % os.path.abspath(path), uri=True)
    con.text_factory = lambda b: b.decode('utf-8', 'surrogateescape')
    return con


def table_cols(con, table):
    """[(name, notnull, pk)] of a table."""
    return [(r[1], r[3], r[5]) for r in con.execute('PRAGMA table_info("%s")' % table)]


def tables_of(con):
    rows = con.execute("SELECT name, sql FROM sqlite_master WHERE type='table'").fetchall()
    virtual = {n for n, s in rows if s and s.upper().startswith('CREATE VIRTUAL')}
    out = []
    for n, s in rows:
        if n in SKIP_TABLES or n.startswith('sqlite_') or n in virtual:
            continue
        if any(n == v + sfx for v in virtual for sfx in FTS_SHADOW):
            continue
        out.append(n)
    return out


def ref_kind(col):
    """Classify a column as a reference to another row."""
    if col in ID_REF_TABLES:
        return 'id:' + ID_REF_TABLES[col]
    if col == 'message_add_on_row_id':
        return 'addon'
    if col == 'call_log_row_id':
        return 'call'
    if col == 'sender_jid_row_id':
        return 'jidc'
    if col.endswith('message_row_id') or col.endswith('message_table_id'):
        return 'msg'
    if col.endswith('jid_row_id') or col == 'lid_row_id' or col.endswith('_lid_row_id'):
        return 'jid'
    if col.endswith('chat_row_id'):
        return 'chat'
    return None


def parse_jid(raw):
    """(user, server, agent, device, type) for a JID string from a legacy table."""
    user, _, server = raw.rpartition('@')
    if not _:
        user, server = '', raw
    device = 0
    if ':' in user and server in ('s.whatsapp.net', 'lid'):
        user, dev = user.split(':', 1)
        device = int(dev) if dev.isdigit() else 0
    jtype = {'s.whatsapp.net': 17 if device else 0, 'g.us': 1, 'temp': 2,
             'status_me': 11}.get(server, 0)
    if server == 'broadcast':
        jtype = 5 if user == 'status' else 3
    return user, server, 0, device, jtype


class Source:
    def __init__(self, path, folder=None):
        self.path = path
        self.folder = folder                    # WhatsApp_<date>, only with --root
        self.name = folder or os.path.basename(path)
        self.con = open_ro(path)
        self.tables = set(tables_of(self.con))
        names = {r[0] for r in self.con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.has_legacy = 'messages' in names
        modern_n = self.con.execute('SELECT count(*) FROM message').fetchone()[0] if 'message' in names else 0
        legacy_n = self.con.execute('SELECT count(*) FROM messages').fetchone()[0] if self.has_legacy else 0
        self.kind = 'legacy' if legacy_n > modern_n else 'modern'
        tbl = 'messages' if self.kind == 'legacy' else 'message'
        self.max_ts = self.con.execute('SELECT max(timestamp) FROM %s' % tbl).fetchone()[0] or 0
        self.cols = {}
        self.msgmap = {}                        # source message id -> output id
        self.callmap = {}
        self.chatmap = {}                       # source chat id -> output chat id
        self.idmap = defaultdict(dict)          # table -> {source _id: output _id}
        self.callref = {}                       # any source call id -> output id (incl. duplicates)
        self.jidraw = {}                        # source jid id -> raw string

    def columns(self, table):
        if table not in self.cols:
            self.cols[table] = [c[0] for c in table_cols(self.con, table)] if table in self.tables else []
        return self.cols[table]

    def q(self, sql, *args):
        return self.con.execute(sql, args)


# --------------------------------------------------------------------------
# Merger
# --------------------------------------------------------------------------


class Merger:
    def __init__(self, sources, template, out_path, follow_number_changes=True, log=print, locator=None):
        self.sources = sources                  # newest first
        self.locator = locator                  # MediaLocator, only with --root
        self.tpl = template
        self.follow = follow_number_changes
        self.log = log
        self.stats = Counter()
        self.unmapped = Counter()
        if os.path.exists(out_path):
            os.remove(out_path)
        self.out = sqlite3.connect(out_path)
        self.out.text_factory = lambda b: b.decode('utf-8', 'surrogateescape')
        self.out.execute('PRAGMA journal_mode=MEMORY')
        self.out.execute('PRAGMA synchronous=OFF')
        self.ocols = {}
        self.sqlcache = {}
        self.out_jid = {}
        self.jidinfo = {}
        self.lid2pn = {}
        self.numchg = {}
        self.chatid = {}                        # canonical raw -> output chat id

    # ---- output helpers ------------------------------------------------
    def create_schema(self):
        tpl = self.tpl.con
        rows = tpl.execute("SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL").fetchall()
        keep = set(tables_of(tpl))
        virtual = {n for t, n, s in rows if t == 'table' and s.upper().startswith('CREATE VIRTUAL')}
        for t, n, s in rows:
            if t == 'table' and (n in keep or n in virtual or n in ('backup_changes', 'android_metadata')):
                try:
                    self.out.execute(s)
                except sqlite3.DatabaseError as e:
                    self.log('  ! could not create table %s: %s' % (n, e))
        self.deferred = [(t, n, s) for t, n, s in rows if t in ('index', 'trigger', 'view')]
        for n in keep:
            self.ocols[n] = table_cols(self.out, n)
        if any(t == 'table' and n == 'android_metadata' for t, n, _ in rows):
            for r in tpl.execute('SELECT * FROM android_metadata'):
                self.out.execute('INSERT INTO android_metadata VALUES (%s)' % ','.join('?' * len(r)), r)

    def finish_schema(self):
        for t, n, s in sorted(self.deferred, key=lambda x: {'index': 0, 'view': 1, 'trigger': 2}[x[0]]):
            m = re.match(r'CREATE UNIQUE INDEX\s+(?:IF NOT EXISTS\s+)?"?\w+"?\s+ON\s+"?(\w+)"?\s*\(([^)]*)\)', s, re.I)
            if m and ' WHERE ' not in s.upper():
                # rows can become duplicates after merging (e.g. the same receipt stored
                # under a LID and under a phone JID): keep the first one.  Rows with a NULL
                # in an indexed column never conflict, so they are left alone.
                table = m.group(1)
                cols = [c.split()[0] for c in m.group(2).split(',')]
                notnull = ' AND '.join('%s IS NOT NULL' % c for c in cols)
                cur = self.out.execute(
                    'DELETE FROM "%s" WHERE %s AND rowid NOT IN (SELECT min(rowid) FROM "%s" WHERE %s GROUP BY %s)'
                    % (table, notnull, table, notnull, ','.join(cols)))
                if cur.rowcount:
                    self.log('  removed %d duplicate rows from %s (unique index %s)' % (cur.rowcount, table, n))
            try:
                self.out.execute(s)
            except sqlite3.DatabaseError as e:
                self.log('  ! could not create %s %s: %s' % (t, n, e))

    def oc(self, table):
        return [c[0] for c in self.ocols.get(table, [])]

    def insert(self, table, row, ignore=True):
        cols = tuple(c for c in row if c in self._ocset(table))
        key = (table, cols, ignore)
        sql = self.sqlcache.get(key)
        if sql is None:
            sql = 'INSERT %sINTO "%s" (%s) VALUES (%s)' % (
                'OR IGNORE ' if ignore else '', table,
                ','.join('"%s"' % c for c in cols), ','.join('?' * len(cols)))
            self.sqlcache[key] = sql
        cur = self.out.execute(sql, [row[c] for c in cols])
        if cur.rowcount == 0:
            self.stats['ignored:' + table] += 1
            return None
        self.stats['rows:' + table] += 1
        return cur.lastrowid

    def _ocset(self, table):
        k = '_set_' + table
        if k not in self.sqlcache:
            self.sqlcache[k] = set(self.oc(table))
        return self.sqlcache[k]

    # ---- identities ----------------------------------------------------
    def load_identities(self):
        for s in self.sources:                  # newest first: first info wins
            if 'jid' not in s.tables:
                continue
            cols = s.columns('jid')
            sel = ['_id', 'user', 'server', 'agent',
                   'device' if 'device' in cols else '0', 'type', 'raw_string']
            for jid_id, user, server, agent, device, jtype, raw in s.q('SELECT %s FROM jid' % ','.join(sel)):
                raw = raw or ('%s@%s' % (user, server) if user else server)
                s.jidraw[jid_id] = raw
                self.jidinfo.setdefault(raw, (user, server, agent, device, jtype))
            if 'jid_map' in s.tables:
                for lid, pn in s.q('SELECT lid_row_id, jid_row_id FROM jid_map'):
                    l, p = s.jidraw.get(lid), s.jidraw.get(pn)
                    if l and p and l != p:
                        self.lid2pn.setdefault(l, p)
        self.log('  identities: %d JIDs known, %d LID->phone mappings' % (len(self.jidinfo), len(self.lid2pn)))
        # number changes (old JID -> new JID), oldest first so newer ones override
        changes = []
        for s in reversed(self.sources):
            if 'message_system_number_change' in s.tables and 'message' in s.tables:
                for o, n, ts in s.q('SELECT n.old_jid_row_id, n.new_jid_row_id, m.timestamp FROM message_system_number_change n '
                                    'JOIN message m ON m._id = n.message_row_id'):
                    changes.append((ts or 0, s.jidraw.get(o), s.jidraw.get(n)))
            if s.has_legacy:
                for act, rr, blob, name, cap, ts in s.q(
                        "SELECT media_size, remote_resource, thumb_image, media_name, media_caption, timestamp "
                        "FROM messages WHERE status=6 AND media_wa_type='0' AND media_size IN (10, 28)"):
                    if act == 28:
                        changes.append((ts or 0, cap, name))
                    else:
                        new = java_load(blob)
                        changes.append((ts or 0, rr, new if isinstance(new, str) else None))
        for ts, old, new in sorted(changes, key=lambda x: x[0]):
            if old and new and old != new and old.endswith('@s.whatsapp.net') and new.endswith('@s.whatsapp.net'):
                self.numchg[old] = new
        self.log('  number changes found: %d (%s)' % (len(self.numchg), 'followed' if self.follow else 'not followed'))

    def canon(self, raw):
        if not raw:
            return raw
        raw = self.lid2pn.get(raw, raw)
        if self.follow and raw in self.numchg:
            seen = {raw}
            while raw in self.numchg and self.numchg[raw] not in seen:
                raw = self.numchg[raw]
                seen.add(raw)
        return raw

    def jid_out(self, raw):
        if not raw or raw == '-1':
            return None
        jid_id = self.out_jid.get(raw)
        if jid_id is None:
            user, server, agent, device, jtype = self.jidinfo.get(raw) or parse_jid(raw)
            jid_id = self.insert('jid', {'user': user, 'server': server, 'agent': agent,
                                         'device': device, 'type': jtype, 'raw_string': raw}, ignore=False)
            self.out_jid[raw] = jid_id
        return jid_id

    def copy_template_jids(self):
        cols = self.tpl.columns('jid')
        for row in self.tpl.q('SELECT %s FROM jid ORDER BY _id' % ','.join(cols)):
            d = dict(zip(cols, row))
            raw = self.tpl.jidraw[d['_id']]
            if raw in self.out_jid:
                continue
            self.insert('jid', d, ignore=False)
            self.out_jid[raw] = d['_id']

    # ---- registry of messages -----------------------------------------
    def build_registry(self):
        winners = {}
        for prio, s in enumerate(self.sources):
            n_read = n_new = 0
            if s.kind == 'legacy':
                rows = s.q("SELECT _id, key_remote_jid, key_from_me, key_id, timestamp FROM messages "
                           "WHERE key_remote_jid <> '-1' AND key_id IS NOT NULL AND coalesce(media_wa_type,'') <> '8'")
            else:
                chat_jid = {cid: s.jidraw.get(j) for cid, j in s.q('SELECT _id, jid_row_id FROM chat')}
                rows = ((mid, chat_jid.get(cid), fm, kid, ts) for mid, cid, fm, kid, ts in
                        s.q('SELECT _id, chat_row_id, from_me, key_id, timestamp FROM message'))
            for mid, raw, fm, kid, ts in rows:
                if not raw or kid is None:
                    self.stats['skipped_messages_without_chat'] += 1
                    continue
                n_read += 1
                key = (self.canon(raw), int(fm or 0), kid)
                if key not in winners:
                    winners[key] = (ts if ts and ts > 0 else 0, len(self.sources) - prio, mid, prio)
                    n_new += 1
            self.log('  %-28s %-7s read %7d messages, %7d new, %6d duplicates of newer snapshots'
                     % (s.name, s.kind, n_read, n_new, n_read - n_new))
        order = sorted(winners.items(), key=lambda kv: kv[1][:3])
        for new_id, (key, (ts, _, mid, prio)) in enumerate(order, start=1):
            self.sources[prio].msgmap[mid] = new_id
        self.winner_chats = {k[0] for k in winners}
        self.log('  total unique messages: %d' % len(order))

    # ---- chats ---------------------------------------------------------
    def build_chats(self):
        chat_rows = {}                          # canonical raw -> (source, kind, row dict)
        tpl_cols = self.tpl.columns('chat')
        for row in self.tpl.q('SELECT %s FROM chat ORDER BY _id' % ','.join(tpl_cols)):
            d = dict(zip(tpl_cols, row))
            raw = self.canon(self.tpl.jidraw.get(d['jid_row_id']))
            if not raw:
                continue
            if raw in self.chatid:
                self.tpl.chatmap[d['_id']] = self.chatid[raw]
                continue
            self.chatid[raw] = d['_id']
            self.tpl.chatmap[d['_id']] = d['_id']
            chat_rows[raw] = (self.tpl, 'modern', d)
        next_id = max(self.chatid.values() or [0]) + 1
        for s in self.sources:
            if s is self.tpl:
                continue
            if 'chat' in s.tables and s.kind == 'modern' or ('chat' in s.tables and s.has_legacy
                                                              and s.q('SELECT count(*) FROM chat').fetchone()[0]):
                cols = s.columns('chat')
                for row in s.q('SELECT %s FROM chat' % ','.join(cols)):
                    d = dict(zip(cols, row))
                    raw = self.canon(s.jidraw.get(d['jid_row_id']))
                    if raw and raw in self.winner_chats and raw not in chat_rows:
                        chat_rows[raw] = (s, 'modern', d)
            if 'chat_list' in s.tables:
                cols = s.columns('chat_list')
                for row in s.q('SELECT %s FROM chat_list' % ','.join(cols)):
                    d = dict(zip(cols, row))
                    raw = self.canon(d.get('key_remote_jid'))
                    if raw and raw in self.winner_chats and raw not in chat_rows:
                        chat_rows[raw] = (s, 'legacy', d)
        for raw in sorted(self.winner_chats - set(self.chatid)):
            self.chatid[raw] = next_id
            next_id += 1
        # per-source chat maps
        for s in self.sources:
            if 'chat' in s.tables:
                for cid, j in s.q('SELECT _id, jid_row_id FROM chat'):
                    raw = self.canon(s.jidraw.get(j))
                    if raw in self.chatid:
                        s.chatmap[cid] = self.chatid[raw]
        # write chat rows
        legacy_map = {'subject': 'subject', 'creation': 'created_timestamp', 'archived': 'archived',
                      'sort_timestamp': 'sort_timestamp', 'mod_tag': 'mod_tag', 'gen': 'gen',
                      'plaintext_disabled': 'plaintext_disabled', 'vcard_ui_dismissed': 'vcard_ui_dismissed',
                      'show_group_description': 'show_group_description',
                      'ephemeral_expiration': 'ephemeral_expiration',
                      'ephemeral_setting_timestamp': 'ephemeral_setting_timestamp'}
        for raw, cid in sorted(self.chatid.items(), key=lambda x: x[1]):
            src = chat_rows.get(raw)
            if src is None:
                d = {}
            elif src[1] == 'legacy':
                d = {dst: src[2].get(k) for k, dst in legacy_map.items() if k in src[2]}
            else:
                d = {k: v for k, v in src[2].items() if ref_kind(k) is None}
            d.update({'_id': cid, 'jid_row_id': self.jid_out(raw)})
            d.setdefault('hidden', 0)
            for c, notnull, _ in self.ocols['chat']:
                if notnull and d.get(c) is None and c not in ('_id',):
                    d[c] = 0
            self.insert('chat', d, ignore=False)
        self.log('  chats: %d' % len(self.chatid))

    # ---- generic row copy ----------------------------------------------
    def media_path(self, s, path, size):
        if self.locator and s.folder:
            return self.locator.locate(s.folder, path, size)
        return path

    def transform(self, s, table, d, chat_default=None):
        """Remap all reference columns of a row from source s; returns False to drop it."""
        for c in list(d):
            kind = ref_kind(c)
            v = d[c]
            if kind is None or v is None or v == 0 or isinstance(v, int) and v < 0:
                continue          # 0 / -1 are "none" / "me" sentinels
            if kind == 'msg':
                nv = s.msgmap.get(v)
            elif kind == 'jid':
                nv = self.jid_out(s.jidraw.get(v))
            elif kind == 'jidc':
                nv = self.jid_out(self.canon(s.jidraw.get(v)))
            elif kind == 'chat':
                nv = s.chatmap.get(v, chat_default)
            elif kind == 'addon':
                nv = s.idmap['message_add_on'].get(v)
            elif kind == 'call':
                nv = s.callref.get(v)
            else:
                nv = s.idmap[kind[3:]].get(v)
            if nv is None:
                self.unmapped['%s.%s' % (table, c)] += 1
                notnull = next((x[1] for x in self.ocols.get(table, []) if x[0] == c), 0)
                nv = 0 if notnull else None
            d[c] = nv
        return True

    def copy_bound(self, s, table, bind_col, bind_map):
        if table not in s.tables or table not in self.ocols:
            return
        ocols = self.oc(table)
        cols = [c for c in s.columns(table) if c in ocols]
        if bind_col not in cols:
            return
        pks = [c for c, _, pk in self.ocols[table] if pk]
        id_col = pks[0] if len(pks) == 1 and pks[0] != bind_col and ref_kind(pks[0]) is None else None
        auto_id = id_col is not None
        rows = s.q('SELECT %s FROM "%s"' % (','.join('"%s"' % c for c in cols), table)).fetchall()
        for row in rows:
            d = dict(zip(cols, row))
            if d[bind_col] not in bind_map:
                self.stats['not_copied:%s' % table] += 1
                continue
            old_id = d.pop(id_col, None) if auto_id else None
            self.transform(s, table, d)
            if d.get('file_path'):              # message_media, message_quoted_media
                d['file_path'] = self.media_path(s, d['file_path'], d.get('file_size'))
            new_id = self.insert(table, d, ignore=True)
            if auto_id and old_id is not None and new_id is not None:
                s.idmap[table][old_id] = new_id

    # ---- calls ---------------------------------------------------------
    def merge_calls(self):
        winners = {}
        for prio, s in enumerate(self.sources):
            if 'call_log' in s.tables:
                for cid, j, fm, call_id, ts in s.q('SELECT _id, jid_row_id, from_me, call_id, timestamp FROM call_log'):
                    raw = self.canon(s.jidraw.get(j))
                    key = ('id', call_id, int(fm or 0)) if call_id else ('ts', raw, ts, int(fm or 0))
                    winners.setdefault(key, (ts or 0, prio, 'modern', cid))
            if 'call_logs' in s.tables and s.has_legacy:
                for cid, raw, fm, kid, ts in s.q('SELECT c._id, m.key_remote_jid, m.key_from_me, m.key_id, '
                                                 'coalesce(c.timestamp, m.timestamp) FROM call_logs c '
                                                 'JOIN messages m ON m._id = c.message_row_id'):
                    key = ('id', kid, int(fm or 0))
                    winners.setdefault(key, (ts or 0, prio, 'legacy', cid))
        order = sorted(winners.values())
        win_id = {}
        for new_id, (ts, prio, kind, cid) in enumerate(order, start=1):
            s = self.sources[prio]
            s.callmap[(kind, cid)] = new_id
            win_id[(prio, kind, cid)] = new_id
        for prio, s in enumerate(self.sources):   # references from duplicates point to the winner
            if 'call_log' in s.tables:
                for cid, j, fm, call_id, ts in s.q('SELECT _id, jid_row_id, from_me, call_id, timestamp FROM call_log'):
                    raw = self.canon(s.jidraw.get(j))
                    key = ('id', call_id, int(fm or 0)) if call_id else ('ts', raw, ts, int(fm or 0))
                    w = winners[key]
                    s.callref[cid] = win_id[(w[1], w[2], w[3])]
        for s in self.sources:
            modern = {k[1]: v for k, v in s.callmap.items() if k[0] == 'modern'}
            legacy = {k[1]: v for k, v in s.callmap.items() if k[0] == 'legacy'}
            if modern:
                cols = [c for c in s.columns('call_log') if c in self.oc('call_log')]
                for row in s.q('SELECT %s FROM call_log' % ','.join(cols)):
                    d = dict(zip(cols, row))
                    if d['_id'] not in modern:
                        continue
                    d['_id'] = modern[d['_id']]
                    d['jid_row_id'] = self.jid_out(self.canon(s.jidraw.get(d['jid_row_id'])))
                    for c in ('group_jid_row_id', 'call_creator_device_jid_row_id'):
                        if d.get(c):
                            d[c] = self.jid_out(s.jidraw.get(d[c])) or 0
                    if s is not self.tpl and d.get('call_link_row_id'):
                        d['call_link_row_id'] = 0
                    self.insert('call_log', d, ignore=False)
            if legacy:
                for cid, raw, fm, kid, tid, ts, mts, video, dur, res, nbytes in s.q(
                        'SELECT c._id, m.key_remote_jid, m.key_from_me, m.key_id, c.transaction_id, c.timestamp, '
                        'm.timestamp, c.video_call, c.duration, c.call_result, c.bytes_transferred '
                        'FROM call_logs c JOIN messages m ON m._id = c.message_row_id'):
                    if cid not in legacy:
                        continue
                    self.insert('call_log', {
                        '_id': legacy[cid], 'jid_row_id': self.jid_out(self.canon(raw)), 'from_me': fm,
                        'call_id': kid, 'transaction_id': tid, 'timestamp': ts or mts, 'video_call': video,
                        'duration': dur, 'call_result': res, 'bytes_transferred': nbytes,
                        'group_jid_row_id': 0, 'call_creator_device_jid_row_id': 0, 'call_link_row_id': 0},
                        ignore=False)
                if 'call_log_participant' in s.tables:
                    for clid, jid, res in s.q('SELECT call_logs_row_id, jid, call_result FROM call_log_participant'):
                        if clid in legacy:
                            self.insert('call_log_participant_v2', {
                                'call_log_row_id': legacy[clid], 'jid_row_id': self.jid_out(self.canon(jid)),
                                'call_result': res})
            s.callmap = modern                   # for call_log_row_id references
        self.log('  calls: %d unique' % len(order))

    # ---- messages ------------------------------------------------------
    def copy_modern_messages(self, s):
        cols = [c for c in s.columns('message') if c in self.oc('message')]
        rows = []
        for row in s.q('SELECT %s FROM message' % ','.join(cols)):
            d = dict(zip(cols, row))
            new_id = s.msgmap.get(d['_id'])
            if new_id is None:
                continue
            d['_id'] = new_id
            d['sort_id'] = new_id
            self.transform(s, 'message', d)
            rows.append(d)
        for d in rows:
            self.insert('message', d, ignore=False)

    def copy_side_tables(self, s):
        tables = [t for t in self.ocols if t in s.tables]
        msg_bound = [t for t in tables if 'message_row_id' in self.oc(t)
                     and 'message_add_on_row_id' not in self.oc(t)
                     and t not in ('message', 'chat') and t not in NOT_COPIED]
        msg_bound.sort(key=lambda t: (FIRST_TABLES.index(t) if t in FIRST_TABLES else 99, t))
        for t in msg_bound:
            self.copy_bound(s, t, 'message_row_id', s.msgmap)
        self.copy_bound(s, 'message_add_on', 'parent_message_row_id', s.msgmap)
        for t in tables:
            cols = self.oc(t)
            if 'message_add_on_row_id' in cols:
                self.copy_bound(s, t, 'message_add_on_row_id', s.idmap['message_add_on'])
            elif 'call_log_row_id' in cols and 'message_row_id' not in cols:
                self.copy_bound(s, t, 'call_log_row_id', s.callmap)
            elif t == 'missed_call_log_participant':
                self.copy_bound(s, t, 'call_logs_row_id', s.idmap['missed_call_logs'])
        return set(msg_bound)

    def copy_aux(self, handled):
        """Copy all other tables of the template snapshot (settings, groups, labels, ...)."""
        s = self.tpl
        for t in sorted(self.ocols):
            if t in handled or t in ('message', 'chat', 'jid', 'call_log', 'message_add_on', 'android_metadata') \
                    or t not in s.tables or t in NOT_COPIED:
                continue
            cols = self.oc(t)
            if 'message_add_on_row_id' in cols or ('call_log_row_id' in cols) or t == 'missed_call_log_participant':
                continue
            scols = [c for c in s.columns(t) if c in cols]
            for row in s.q('SELECT %s FROM "%s"' % (','.join('"%s"' % c for c in scols), t)):
                d = dict(zip(scols, row))
                self.transform(s, t, d)
                self.insert(t, d)
        # union of identity / group tables from older snapshots
        groups_done = {r[0] for r in self.out.execute('SELECT DISTINCT group_jid_row_id FROM group_participant_user')} \
            if 'group_participant_user' in self.ocols else set()
        for s in self.sources:
            if s is self.tpl:
                continue
            for t in ('jid_map', 'lid_display_name', 'media_refs'):
                if t in s.tables and t in self.ocols:
                    scols = [c for c in s.columns(t) if c in self.oc(t) and c != '_id']
                    for row in s.q('SELECT %s FROM "%s"' % (','.join(scols), t)):
                        d = dict(zip(scols, row))
                        self.transform(s, t, d)
                        if all(d.get(c) for c in scols if ref_kind(c) == 'jid'):
                            self.insert(t, d)
            new_groups = set()
            if 'group_participant_user' in s.tables:
                scols = [c for c in s.columns('group_participant_user') if c in self.oc('group_participant_user') and c != '_id']
                for row in s.q('SELECT %s FROM group_participant_user' % ','.join(scols)):
                    d = dict(zip(scols, row))
                    self.transform(s, 'group_participant_user', d)
                    if d['group_jid_row_id'] and d['user_jid_row_id'] and d['group_jid_row_id'] not in groups_done:
                        self.insert('group_participant_user', d)
                        new_groups.add(d['group_jid_row_id'])
            elif 'group_participants' in s.tables:
                for gjid, jid, admin, pending in s.q('SELECT gjid, jid, admin, pending FROM group_participants'):
                    g = self.jid_out(gjid)
                    u = self.jid_out(self.canon(jid)) if jid else None
                    if g and u and g not in groups_done:
                        self.insert('group_participant_user', {'group_jid_row_id': g, 'user_jid_row_id': u,
                                                               'rank': admin, 'pending': pending})
                        new_groups.add(g)
            groups_done |= new_groups

    # ---- legacy conversion --------------------------------------------
    def convert_legacy(self, s):
        """Convert rows of a legacy `messages` table (and its side tables) to the modern layout."""
        cols = s.columns('messages')
        key2id = {}
        thumbs = {}
        if 'message_thumbnails' in s.tables:
            for blob, kr, fm, kid in s.q('SELECT thumbnail, key_remote_jid, key_from_me, key_id FROM message_thumbnails'):
                thumbs[(kr, int(fm or 0), kid)] = blob
        quotes = {}
        if 'messages_quotes' in s.tables:
            qcols = s.columns('messages_quotes')
            for row in s.q('SELECT %s FROM messages_quotes' % ','.join(qcols)):
                d = dict(zip(qcols, row))
                quotes[d['_id']] = d
        vcards = defaultdict(list)
        if 'messages_vcards' in s.tables:
            for vid, mid, vcard in s.q('SELECT _id, message_row_id, vcard FROM messages_vcards'):
                vcards[mid].append((vid, vcard))
        has_media = has_rcpt = False
        if 'message_media' in s.tables:
            has_media = s.q('SELECT count(*) FROM message_media').fetchone()[0] > 0
        if 'receipt_user' in s.tables:
            has_rcpt = s.q('SELECT count(*) FROM receipt_user').fetchone()[0] > 0
        jd_fail = 0
        for row in s.q('SELECT %s FROM messages' % ','.join(cols)):
            r = dict(zip(cols, row))
            key2id[(r['key_remote_jid'], r['key_id'])] = r['_id']
            nid = s.msgmap.get(r['_id'])
            if nid is None:
                continue
            raw = r['key_remote_jid']
            chat = self.chatid[self.canon(raw)]
            mtype = int(r['media_wa_type']) if str(r['media_wa_type'] or '0').lstrip('-').isdigit() else 0
            system = r['status'] == 6 and mtype == 0
            if system:
                mtype = 7
            fm = int(r['key_from_me'] or 0)
            sender = None
            rr = r.get('remote_resource')
            if rr and not fm:
                sender = self.jid_out(self.canon(rr))
            text = None
            if system:
                action = r['media_size']
                text = r['data'] if action != 6 else None
                if action in (46, 50) and r.get('media_name'):
                    text = r['media_name']
                sender = self.jid_out(self.canon(rr)) if rr else None
            elif mtype == 0:
                text = r['data']
            elif mtype == 4:
                text = r.get('media_name')
            elif mtype in MEDIA_TYPES or mtype == 16:
                text = r.get('media_caption')
            lookup = 0
            mentions = [x for x in (r.get('mentioned_jids') or '').split(',') if x]
            if mentions:
                lookup |= 1
            q = quotes.get(r.get('quoted_row_id')) if r.get('quoted_row_id') else None
            if q:
                lookup |= 2
            self.insert('message', {
                '_id': nid, 'chat_row_id': chat, 'from_me': fm, 'key_id': r['key_id'],
                'sender_jid_row_id': sender, 'status': r['status'], 'broadcast': 0,
                'recipient_count': r.get('recipient_count'), 'participant_hash': r.get('participant_hash'),
                'origination_flags': 0, 'origin': r.get('origin'), 'timestamp': r['timestamp'],
                'received_timestamp': r.get('received_timestamp'),
                'receipt_server_timestamp': r.get('receipt_server_timestamp'),
                'message_type': mtype, 'text_data': text, 'starred': r.get('starred'),
                'lookup_tables': lookup, 'message_add_on_flags': 0, 'sort_id': nid}, ignore=False)
            self.stats['legacy_converted'] += 1
            blob = r.get('thumb_image')
            jd = java_load(blob) if isinstance(blob, (bytes, bytearray)) else None
            if isinstance(blob, (bytes, bytearray)) and blob[:2] == b'\xac\xed' and jd is None:
                jd_fail += 1
            # thumbnails
            th = thumbs.get((raw, fm, r['key_id']))
            if th is None and is_jpeg(r.get('raw_data')):
                th = r['raw_data']
            if th is None and mtype == 0:
                th = jd if is_jpeg(jd) else (blob if is_jpeg(blob) else None)
            if th is not None:
                self.insert('message_thumbnail', {'message_row_id': nid, 'thumbnail': th})
            # media
            if mtype in MEDIA_TYPES:
                md = jd if isinstance(jd, JavaObject) and jd.get('__class__') == 'com.whatsapp.MediaData' else {}
                fsize = md.get('fileSize') or r.get('media_size')
                fpath = relative_media_path(java_file_path(md.get('file')))
                if not has_media:               # otherwise copy_side_tables() wrote the row
                    fpath = self.media_path(s, fpath, fsize)
                self.insert('message_media', {
                    'message_row_id': nid, 'chat_row_id': chat, 'multicast_id': r.get('multicast_id'),
                    'autotransfer_retry_enabled': md.get('autodownloadRetryEnabled'),
                    'media_job_uuid': md.get('mediaJobUuid'), 'transferred': md.get('transferred'),
                    'transcoded': md.get('transcoded'),
                    'file_path': fpath, 'file_size': fsize,
                    'suspicious_content': md.get('suspiciousContent'), 'trim_from': md.get('trimFrom'),
                    'trim_to': md.get('trimTo'), 'face_x': md.get('faceX'), 'face_y': md.get('faceY'),
                    'media_key': md.get('mediaKey'), 'media_key_timestamp': md.get('mediaKeyTimestampMs'),
                    'width': md.get('width'), 'height': md.get('height'),
                    'has_streaming_sidecar': md.get('hasStreamingSidecar'),
                    'gif_attribution': md.get('gifAttribution'),
                    'thumbnail_height_width_ratio': md.get('thumbnailHeightWidthRatio'),
                    'direct_path': md.get('directPath'), 'first_scan_sidecar': md.get('firstScanSidecar'),
                    'first_scan_length': md.get('firstScanLength'), 'message_url': r.get('media_url'),
                    'mime_type': r.get('media_mime_type'), 'file_length': r.get('media_size'),
                    'media_name': r.get('media_name'), 'file_hash': r.get('media_hash'),
                    'media_duration': r.get('media_duration'), 'enc_file_hash': r.get('media_enc_hash'),
                    'doodle_id': md.get('doodleId'), 'mute_video': 0})
                if not has_media:
                    self.stats['legacy_media_path_found' if md.get('file') else 'legacy_media_path_missing'] += 1
            # link preview of text messages
            if mtype == 0 and not system and (r.get('media_url') or r.get('media_name') or r.get('media_caption')):
                self.insert('message_text', {'message_row_id': nid, 'description': r.get('media_caption'),
                                             'page_title': r.get('media_name'), 'url': r.get('media_url'),
                                             'preview_type': r.get('preview_type'), 'invite_link_group_type': 0})
            # location
            if mtype in (5, 16):
                place = r.get('media_name')
                name, _, addr = (place or '').partition('\n')
                self.insert('message_location', {
                    'message_row_id': nid, 'chat_row_id': chat, 'latitude': r.get('latitude'),
                    'longitude': r.get('longitude'), 'place_name': name or None, 'place_address': addr or None,
                    'url': r.get('media_url'),
                    'live_location_share_duration': r.get('media_duration') if mtype == 16 else None})
            # vCards
            if mtype == 4:
                vs = vcards.get(r['_id']) or [(None, r.get('data'))]
                for old_vid, vcard in vs:
                    new_vid = self.insert('message_vcard', {'message_row_id': nid, 'vcard': vcard})
                    if old_vid is not None and new_vid:
                        s.idmap['legacy_vcard'][old_vid] = new_vid
            # deleted ("this message was deleted")
            if mtype == 15:
                self.insert('message_revoked', {'message_row_id': nid,
                                                'revoked_key_id': r.get('media_name') or r['key_id']})
            # forwarded
            if r.get('forwarded'):
                self.insert('message_forwarded', {'message_row_id': nid, 'forward_score': r['forwarded']})
            # mentions
            for m in mentions:
                self.insert('message_mentions', {'message_row_id': nid, 'jid_row_id': self.jid_out(self.canon(m))})
            # quoted message
            if q:
                self.legacy_quote(s, nid, chat, q)
            # system message details
            if system:
                self.legacy_system(nid, r, jd)
        if jd_fail:
            self.log('  ! %d serialized blobs could not be decoded' % jd_fail)
        # links
        if 'messages_links' in s.tables:
            for mid, idx in s.q('SELECT message_row_id, link_index FROM messages_links'):
                nid = s.msgmap.get(mid)
                if nid:
                    chat = self.out.execute('SELECT chat_row_id FROM message WHERE _id=?', (nid,)).fetchone()[0]
                    self.insert('message_link', {'chat_row_id': chat, 'message_row_id': nid, 'link_index': idx})
        if 'messages_vcards_jids' in s.tables:
            for mid, vjid, vrow in s.q('SELECT message_row_id, vcard_jid, vcard_row_id FROM messages_vcards_jids'):
                nid = s.msgmap.get(mid)
                if nid:
                    self.insert('message_vcard_jid', {'message_row_id': nid,
                                                      'vcard_jid_row_id': self.jid_out(self.canon(vjid)),
                                                      'vcard_row_id': s.idmap['legacy_vcard'].get(vrow)})
        # receipts (only when the snapshot has no receipt_user table of its own)
        if 'receipts' in s.tables and not has_rcpt:
            for kr, kid, rr, rcv, read, played in s.q(
                    'SELECT key_remote_jid, key_id, remote_resource, receipt_device_timestamp, '
                    'read_device_timestamp, played_device_timestamp FROM receipts'):
                nid = s.msgmap.get(key2id.get((kr, kid)))
                if nid:
                    self.insert('receipt_user', {'message_row_id': nid,
                                                 'receipt_user_jid_row_id': self.jid_out(self.canon(rr or kr)),
                                                 'receipt_timestamp': rcv, 'read_timestamp': read,
                                                 'played_timestamp': played})

    def legacy_text(self, q):
        t = int(q['media_wa_type']) if str(q.get('media_wa_type') or '0').lstrip('-').isdigit() else 0
        if t == 0:
            return t, q.get('data')
        if t == 4:
            return t, q.get('media_name')
        return t, q.get('media_caption')

    def legacy_quote(self, s, nid, chat, q):
        qtype, qtext = self.legacy_text(q)
        qraw = self.canon(q['key_remote_jid'])
        self.insert('message_quoted', {
            'message_row_id': nid, 'chat_row_id': chat,
            'parent_message_chat_row_id': self.chatid.get(qraw, chat),
            'from_me': int(q.get('key_from_me') or 0),
            'sender_jid_row_id': self.jid_out(self.canon(q.get('remote_resource'))) if q.get('remote_resource') else None,
            'key_id': q['key_id'], 'timestamp': q.get('timestamp'), 'message_type': qtype,
            'origin': q.get('origin'), 'text_data': qtext,
            'payment_transaction_id': q.get('payment_transaction_id'), 'lookup_tables': 0})
        blob = q.get('thumb_image')
        thumb = q.get('raw_data') if is_jpeg(q.get('raw_data')) else None
        if qtype in MEDIA_TYPES:
            md = java_load(blob) or {}
            md = md if isinstance(md, JavaObject) else {}
            fsize = md.get('fileSize') or q.get('media_size')
            self.insert('message_quoted_media', {
                'message_row_id': nid, 'media_job_uuid': md.get('mediaJobUuid'),
                'transferred': md.get('transferred'),
                'file_path': self.media_path(s, relative_media_path(java_file_path(md.get('file'))), fsize),
                'file_size': fsize, 'media_key': md.get('mediaKey'),
                'media_key_timestamp': md.get('mediaKeyTimestampMs'), 'width': md.get('width'),
                'height': md.get('height'), 'direct_path': md.get('directPath'),
                'message_url': q.get('media_url'), 'mime_type': q.get('media_mime_type'),
                'file_length': q.get('media_size'), 'media_name': q.get('media_name'),
                'file_hash': q.get('media_hash'), 'media_duration': q.get('media_duration'),
                'enc_file_hash': q.get('media_enc_hash'), 'thumbnail': thumb,
                'media_caption': q.get('media_caption')})
        elif qtype in (5, 16):
            self.insert('message_quoted_location', {'message_row_id': nid, 'latitude': q.get('latitude'),
                                                    'longitude': q.get('longitude'),
                                                    'place_name': q.get('media_name'), 'url': q.get('media_url'),
                                                    'thumbnail': thumb})
        elif qtype == 4:
            self.insert('message_quoted_vcard', {'message_row_id': nid, 'vcard': q.get('data')})
        elif qtype == 0:
            jd = java_load(blob)
            thumb = thumb or (jd if is_jpeg(jd) else (blob if is_jpeg(blob) else None))
            if thumb:
                self.insert('message_quoted_text', {'message_row_id': nid, 'thumbnail': thumb})

    def legacy_system(self, nid, r, jd):
        action = r['media_size'] or 0
        self.insert('message_system', {'message_row_id': nid, 'action_type': action})
        if action == 1 and isinstance(jd, str):
            self.insert('message_system_value_change', {'message_row_id': nid, 'old_data': jd})
        elif action == 6:
            pc = jd if isinstance(jd, JavaObject) else {}
            self.insert('message_system_photo_change', {
                'message_row_id': nid, 'new_photo_id': r.get('data') or pc.get('newPhotoId'),
                'old_photo': pc.get('oldPhoto'), 'new_photo': pc.get('newPhoto')})
        elif action == 10:
            self.insert('message_system_number_change', {
                'message_row_id': nid, 'old_jid_row_id': self.jid_out(r.get('remote_resource')),
                'new_jid_row_id': self.jid_out(jd) if isinstance(jd, str) else None})
        elif action == 28:
            self.insert('message_system_number_change', {
                'message_row_id': nid, 'old_jid_row_id': self.jid_out(r.get('media_caption')),
                'new_jid_row_id': self.jid_out(r.get('media_name'))})
        participants = java_list(jd)
        if participants:
            if action in (12, 13, 14, 15, 20):
                self.insert('message_system_group', {'message_row_id': nid, 'is_me_joined': 0})
            for p in participants:
                if isinstance(p, str):
                    self.insert('message_system_chat_participant',
                                {'message_row_id': nid, 'user_jid_row_id': self.jid_out(self.canon(p))})

    # ---- finishing -----------------------------------------------------
    def fix_chat_pointers(self):
        cols = set(self.oc('chat'))
        self.out.execute('CREATE TEMP TABLE agg AS SELECT chat_row_id cid, max(_id) mx, max(timestamp) mts '
                         'FROM message GROUP BY chat_row_id')
        self.out.execute('CREATE INDEX temp.agg_cid ON agg(cid)')
        sets = []
        for c in ('display_message_row_id', 'last_message_row_id', 'last_read_message_row_id',
                  'last_read_receipt_sent_message_row_id', 'display_message_sort_id', 'last_message_sort_id',
                  'last_read_message_sort_id', 'last_read_receipt_sent_message_sort_id'):
            if c in cols:
                sets.append('%s=(SELECT mx FROM agg WHERE cid=chat._id)' % c)
        for c in ('last_important_message_row_id', 'last_message_reaction_row_id',
                  'last_seen_message_reaction_row_id', 'change_number_notified_message_row_id',
                  'last_read_ephemeral_message_row_id'):
            if c in cols:
                sets.append('%s=NULL' % c)
        for c in ('unseen_message_count', 'unseen_missed_calls_count', 'unseen_row_count',
                  'unseen_important_message_count', 'unseen_message_reaction_count',
                  'unseen_comment_message_count', 'unseen_earliest_message_received_time'):
            if c in cols:
                sets.append('%s=0' % c)
        if 'sort_timestamp' in cols:
            sets.append('sort_timestamp=max(coalesce(sort_timestamp,0), coalesce((SELECT mts FROM agg WHERE cid=chat._id),0))')
        self.out.execute('UPDATE chat SET ' + ', '.join(sets))

    def run(self):
        t0 = time.time()
        self.log('schema: from %s' % self.tpl.name)
        self.create_schema()
        self.log('identities:')
        self.load_identities()
        self.copy_template_jids()
        self.log('messages:')
        self.build_registry()
        self.build_chats()
        self.merge_calls()
        handled = set()
        for s in self.sources:
            if s.kind == 'modern':
                self.copy_modern_messages(s)
            handled |= self.copy_side_tables(s)
            if s.kind == 'legacy':
                self.convert_legacy(s)
        self.copy_aux(handled)
        self.fix_chat_pointers()
        self.log('indexes / triggers / views:')
        self.finish_schema()
        self.out.commit()
        self.log('done in %.0f s' % (time.time() - t0))

    def report(self):
        self.log('\nrows written per table (top 40):')
        rows = sorted(((k[5:], v) for k, v in self.stats.items() if k.startswith('rows:')), key=lambda x: -x[1])
        for t, n in rows[:40]:
            self.log('  %-45s %9d' % (t, n))
        if self.locator:
            self.log('\nmedia paths (relative to the backup root):')
            for k, v in self.locator.stats.most_common():
                self.log('  %-45s %9d' % (k, v))
        other = {k: v for k, v in self.stats.items() if not k.startswith('rows:')}
        if other:
            self.log('\nother counters:')
            for k, v in sorted(other.items()):
                self.log('  %-60s %9d' % (k, v))
        if self.unmapped:
            self.log('\nreferences that could not be remapped (set to NULL/0):')
            for k, v in self.unmapped.most_common(25):
                self.log('  %-60s %9d' % (k, v))


# --------------------------------------------------------------------------
# wa.db (contacts)
# --------------------------------------------------------------------------

# names filled from older files when no newer file has one; columns of a group stay together
NAME_GROUPS = (('display_name', 'given_name', 'family_name', 'sort_name'), ('wa_name',))


def merge_wa(paths, out_path, log=print):
    def label(p):                               # WhatsApp_<date>/wa.db or just the file name
        folder = os.path.basename(os.path.dirname(os.path.abspath(p)))
        name = os.path.basename(p)
        return folder + '/' + name if DATED_FOLDER.fullmatch(folder) else name
    srcs = sorted(paths, key=lambda p: os.path.getmtime(p), reverse=True)
    tables = [(p, set(tables_of(open_ro(p)))) for p in srcs]
    tpl = max(tables, key=lambda x: (len(x[1]), os.path.getmtime(x[0])))[0]
    order = [tpl] + [p for p in srcs if p != tpl]
    if os.path.exists(out_path):
        os.remove(out_path)
    out = sqlite3.connect(out_path)
    out.text_factory = lambda b: b.decode('utf-8', 'surrogateescape')
    tcon = open_ro(tpl)
    rows = tcon.execute("SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL").fetchall()
    virtual = {n for t, n, s in rows if t == 'table' and s.upper().startswith('CREATE VIRTUAL')}
    # creating a full-text table also creates its shadow tables
    shadow = {v + sfx for v in virtual for sfx in FTS_SHADOW}
    for t, n, s in rows:
        if t == 'table' and not n.startswith('sqlite_') and n not in shadow:
            out.execute(s)
    log('wa.db: schema from %s' % label(tpl))
    keyed = {'wa_contacts': 'jid', 'wa_vnames': 'jid', 'wa_group_descriptions': 'jid',
             'wa_group_admin_settings': 'jid', 'wa_biz_profiles': 'jid'}
    seen = defaultdict(set)
    named = defaultdict(set)                    # name column -> jids that have one
    for p in order:
        con = open_ro(p)
        added, filled = Counter(), Counter()
        for t in tables_of(con):
            if t not in {n for _, n, _ in rows}:
                continue
            ocols = [c[0] for c in table_cols(out, t)]
            scols = [c for c in (x[0] for x in table_cols(con, t)) if c in ocols]
            if p != tpl and t not in keyed:
                continue
            key = keyed.get(t)
            if p != tpl:
                scols = [c for c in scols if c != '_id']
            for r in con.execute('SELECT %s FROM "%s"' % (','.join('"%s"' % c for c in scols), t)):
                d = dict(zip(scols, r))
                if key and key in d:
                    known = p != tpl and d[key] in seen[t]
                    if t == 'wa_contacts':
                        for group in NAME_GROUPS:
                            if not d.get(group[0]) or d[key] in named[group[0]]:
                                continue
                            named[group[0]].add(d[key])
                            if known:
                                cols = [c for c in group if d.get(c)]
                                out.execute('UPDATE wa_contacts SET %s WHERE jid=?' % ','.join(
                                    '"%s"=?' % c for c in cols), [d[c] for c in cols] + [d[key]])
                                filled[group[0]] += 1
                    if known:
                        continue
                    seen[t].add(d[key])
                cur = out.execute('INSERT OR IGNORE INTO "%s" (%s) VALUES (%s)' % (
                    t, ','.join('"%s"' % c for c in scols), ','.join('?' * len(scols))), [d[c] for c in scols])
                added[t] += cur.rowcount
        log('  %-30s +%d contacts, +%d other rows, filled %d saved names and %d profile names' % (
            label(p), added['wa_contacts'], sum(added.values()) - added['wa_contacts'],
            filled['display_name'], filled['wa_name']))
    for t, n, s in rows:
        if t in ('index', 'trigger', 'view'):
            try:
                out.execute(s)
            except sqlite3.DatabaseError as e:
                log('  ! could not create %s %s: %s' % (t, n, e))
    out.commit()
    log('  total contacts: %d' % out.execute('SELECT count(DISTINCT jid) FROM wa_contacts').fetchone()[0])


# --------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('sources', nargs='*', help='msgstore databases (any order, any format)')
    ap.add_argument('--root', help='folder holding WhatsApp_<year-month-date> backup folders; merges each '
                                   'msgstore.db (and wa.db with --wa-out) and stores media paths as '
                                   'WhatsApp_<date>/Media/...')
    ap.add_argument('--out', help='output msgstore database (overwritten)')
    ap.add_argument('--template', help='database whose schema is used (default: newest modern source)')
    ap.add_argument('--no-number-changes', action='store_true',
                    help='keep chats of a contact\'s old and new phone numbers separate')
    ap.add_argument('--wa', nargs='*', default=[], help='wa.db contact databases to merge (with --root: in addition to those found there)')
    ap.add_argument('--wa-out', help='output wa.db (overwritten)')
    a = ap.parse_args()
    inputs = [(p, None) for p in a.sources]     # (path, folder)
    locator = None
    if a.root:
        if a.sources:
            ap.error('give either --root or single msgstore databases, not both')
        if not os.path.isdir(a.root):
            ap.error('--root is not a folder: %s' % a.root)
        folders = dated_folders(a.root)
        if not folders:
            ap.error('no WhatsApp_<year-month-date> folder with a msgstore.db in %s' % a.root)
        inputs = [(os.path.join(a.root, f, 'msgstore.db'), f) for f in folders]
        if a.wa_out:
            a.wa += [p for p in (os.path.join(a.root, f, 'wa.db') for f in folders) if os.path.isfile(p)]
    if inputs and not a.out:
        ap.error('--out is required')
    if a.wa and not a.wa_out:
        ap.error('--wa-out is required with --wa')
    used = {os.path.realpath(p) for p in [p for p, _ in inputs] + a.wa}
    for opt, p in (('--out', a.out), ('--wa-out', a.wa_out)):
        if p and os.path.realpath(p) in used:
            ap.error('%s must not be one of the inputs' % opt)
    for p in [p for p, _ in inputs] + a.wa:
        if has_pending_wal(p):
            print('warning: %s-wal holds changes that are not read; checkpoint the database first' % p,
                  file=sys.stderr)
    if inputs:
        if a.root:
            print('media files: indexing %d folders' % len(folders))
            locator = MediaLocator(a.root, folders)
        sources = sorted((Source(p, f) for p, f in inputs), key=lambda s: s.max_ts, reverse=True)
        modern = [s for s in sources if s.kind == 'modern']
        tpl = next((s for s in sources if a.template and os.path.samefile(s.path, a.template)), None) \
            or (modern[0] if modern else sources[0])
        if tpl.kind != 'modern':
            ap.error('the template must be a modern-format msgstore.db')
        os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
        m = Merger(sources, tpl, a.out, follow_number_changes=not a.no_number_changes, locator=locator)
        m.run()
        m.report()
    if a.wa:
        os.makedirs(os.path.dirname(os.path.abspath(a.wa_out)), exist_ok=True)
        merge_wa(a.wa, a.wa_out)


if __name__ == '__main__':
    main()
