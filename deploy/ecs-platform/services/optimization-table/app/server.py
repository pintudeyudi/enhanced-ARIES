#!/usr/bin/env python3
"""Small persistent, capability-link shared table. No benchmark APIs."""
import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

COLUMNS = ['优化项', '优化指标', '说明', 'arm优化效果', 'x86优化效果']
INITIAL = [
    ['范围绑核', '', '沙箱CPU全范围飘改为单numa上1:1范围绑核，减少了cache miss，优化9%', '', ''],
    ['numa亲和', '', '', '', ''],
    ['cache', '', '', '', ''],
    ['allocate', '', '', '', ''],
    ['LibreOffice', '', '', '', ''],
]

def now():
    return datetime.now(timezone.utc).isoformat()

def valid_text(value, limit):
    if not isinstance(value, str) or len(value)>limit:
        return False
    try:
        value.encode('utf-8')
        return True
    except UnicodeEncodeError:
        return False

class Store:
    """A transactional table with stable column IDs and per-cell optimistic edits."""
    CELL_DDL = """(row_id TEXT NOT NULL, col INTEGER NOT NULL,
        value TEXT NOT NULL, version INTEGER NOT NULL, updated_at TEXT NOT NULL,
        updated_by TEXT NOT NULL, PRIMARY KEY(row_id,col),
        FOREIGN KEY(row_id) REFERENCES rows(id), FOREIGN KEY(col) REFERENCES columns(id))"""

    def __init__(self, path):
        self.path = str(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS meta (id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS rows (id TEXT PRIMARY KEY, position INTEGER NOT NULL UNIQUE)')
            db.execute('CREATE TABLE IF NOT EXISTS history (revision INTEGER PRIMARY KEY,row_id TEXT NOT NULL,col INTEGER,old_value TEXT,new_value TEXT,editor TEXT NOT NULL,changed_at TEXT NOT NULL)')
            if 'details' not in {r['name'] for r in db.execute('PRAGMA table_info(history)')}:
                db.execute('ALTER TABLE history ADD COLUMN details TEXT')
            has_columns = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='columns'").fetchone() is not None
            has_cells = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cells'").fetchone() is not None
            if not has_columns:
                db.execute('CREATE TABLE columns (id INTEGER PRIMARY KEY AUTOINCREMENT, position INTEGER NOT NULL UNIQUE, name TEXT NOT NULL)')
                db.executemany('INSERT INTO columns(id,position,name) VALUES(?,?,?)', [(i,i,name) for i,name in enumerate(COLUMNS)])
            if has_cells and not has_columns:
                # Upgrade the fixed five-column schema without changing values,
                # versions, timestamps, row IDs, or pre-existing history.
                db.execute('CREATE TABLE cells_migration '+self.CELL_DDL)
                db.execute('INSERT INTO cells_migration SELECT row_id,col,value,version,updated_at,updated_by FROM cells')
                db.execute('DROP TABLE cells')
                db.execute('ALTER TABLE cells_migration RENAME TO cells')
            elif not has_cells:
                db.execute('CREATE TABLE cells '+self.CELL_DDL)
            if db.execute('SELECT 1 FROM meta WHERE id=1').fetchone() is None:
                db.execute('INSERT INTO meta VALUES(1,0)')
                stamp = now()
                for i, row in enumerate(INITIAL):
                    rid = 'initial-' + str(i + 1)
                    db.execute('INSERT INTO rows VALUES(?,?)', (rid,i))
                    db.executemany('INSERT INTO cells VALUES(?,?,?,?,?,?)',[(rid,j,v,0,stamp,'初始录入') for j,v in enumerate(row)])

    @contextmanager
    def connection(self):
        db=sqlite3.connect(self.path, timeout=10)
        db.row_factory=sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA busy_timeout=10000')
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def cell(row):
        return {k:row[k] for k in ('value','version','updated_at','updated_by')}

    @staticmethod
    def editor(payload):
        editor=payload.get('editor','')
        if not valid_text(editor,80):
            return None
        return editor.strip() or '未署名'

    @staticmethod
    def revision(db):
        return db.execute('SELECT revision FROM meta WHERE id=1').fetchone()[0]

    @staticmethod
    def audit(db, revision, row_id, col, old_value, new_value, editor, stamp, details=None):
        db.execute('UPDATE meta SET revision=? WHERE id=1',(revision,))
        db.execute('INSERT INTO history(revision,row_id,col,old_value,new_value,editor,changed_at,details) VALUES(?,?,?,?,?,?,?,?)',
            (revision,row_id,col,old_value,new_value,editor,stamp,
             json.dumps(details,ensure_ascii=False) if details is not None else None))

    def snapshot(self):
        with self.connection() as db:
            db.execute('BEGIN')
            revision=self.revision(db)
            columns=list(db.execute('SELECT id,name FROM columns ORDER BY position'))
            rows=[]
            for row in db.execute('SELECT id FROM rows ORDER BY position'):
                cells=db.execute('SELECT c.* FROM cells c JOIN columns k ON c.col=k.id WHERE c.row_id=? ORDER BY k.position',(row['id'],))
                rows.append({'id':row['id'],'cells':[self.cell(x) for x in cells]})
            return {'revision':revision,'columns':[c['name'] for c in columns], 'column_ids':[c['id'] for c in columns],'rows':rows}

    def edit(self, payload, client_schema=None):
        rid=payload.get('row_id');col=payload.get('column');value=payload.get('value');version=payload.get('expected_version')
        if not valid_text(rid,100) or type(col) is not int or not 0<=col<2**53 or not valid_text(value,20000) or type(version) is not int or not 0<=version<2**53:
            return 400,{'error':'invalid_cell'}
        editor=self.editor(payload)
        if editor is None:return 400,{'error':'invalid_editor'}
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if client_schema!='2' and [c['id'] for c in db.execute('SELECT id FROM columns ORDER BY position')]!=list(range(5)):
                return 409,{'error':'client_refresh_required','revision':self.revision(db)}
            row=db.execute('SELECT * FROM cells WHERE row_id=? AND col=?',(rid,col)).fetchone()
            if row is None:return 404,{'error':'not_found'}
            rev=self.revision(db)
            if row['version']!=version:return 409,{'error':'conflict','cell':self.cell(row),'revision':rev}
            if row['value']==value:return 200,{'cell':self.cell(row),'revision':rev}
            stamp=now();rev+=1
            db.execute('UPDATE cells SET value=?,version=?,updated_at=?,updated_by=? WHERE row_id=? AND col=?',(value,row['version']+1,stamp,editor,rid,col))
            self.audit(db,rev,rid,col,row['value'],value,editor,stamp)
            return 200,{'revision':rev,'cell':{'value':value,'version':row['version']+1,'updated_at':stamp,'updated_by':editor}}

    def add(self,payload):
        editor=self.editor(payload)
        if editor is None:return 400,{'error':'invalid_editor'}
        expected=payload.get('expected_revision')
        if 'expected_revision' in payload and (type(expected) is not int or not 0<=expected<2**53):return 400,{'error':'invalid_revision'}
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            current=self.revision(db)
            if 'expected_revision' in payload and expected!=current:return 409,{'error':'revision_conflict','revision':current}
            count=db.execute('SELECT count(*) FROM rows').fetchone()[0]
            if count>=200:return 400,{'error':'row_limit'}
            position=db.execute('SELECT COALESCE(MAX(position),-1)+1 FROM rows').fetchone()[0]
            columns=[c['id'] for c in db.execute('SELECT id FROM columns ORDER BY position')]
            rev=self.revision(db)+1
            rid=secrets.token_hex(12);stamp=now()
            db.execute('INSERT INTO rows VALUES(?,?)',(rid,position))
            db.executemany('INSERT INTO cells VALUES(?,?,?,?,?,?)',[(rid,col,'',0,stamp,editor) for col in columns])
            self.audit(db,rev,rid,None,None,None,editor,stamp,{'operation':'add_row','position':position,'column_ids':columns})
            return 201,{'revision':rev,'column_ids':columns,'row':{'id':rid,'cells':[{'value':'','version':0,'updated_at':stamp,'updated_by':editor} for _ in columns]}}

    def structural_validation(self,payload):
        expected=payload.get('expected_revision')
        if type(expected) is not int or not 0<=expected<2**53:
            return None,(400,{'error':'invalid_revision'})
        editor=self.editor(payload)
        if editor is None:return None,(400,{'error':'invalid_editor'})
        return (expected,editor),None

    def add_column(self,payload):
        checked,error=self.structural_validation(payload)
        if error:return error
        expected,editor=checked
        name=payload.get('name')
        if not valid_text(name,80) or not name.strip():return 400,{'error':'invalid_column_name'}
        name=name.strip()
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            rev=self.revision(db)
            if rev!=expected:return 409,{'error':'revision_conflict','revision':rev}
            if db.execute('SELECT count(*) FROM columns').fetchone()[0]>=20:return 400,{'error':'column_limit'}
            position=db.execute('SELECT COALESCE(MAX(position),-1)+1 FROM columns').fetchone()[0]
            col=db.execute('INSERT INTO columns(position,name) VALUES(?,?)',(position,name)).lastrowid
            stamp=now()
            db.execute("INSERT INTO cells(row_id,col,value,version,updated_at,updated_by) SELECT id,?,'',0,?,? FROM rows",(col,stamp,editor))
            self.audit(db,rev+1,'@column',col,None,name,editor,stamp,{'operation':'add_column','column':{'id':col,'position':position,'name':name}})
            return 201,{'revision':rev+1,'column':{'id':col,'name':name}}

    def delete_row(self,rid,payload):
        checked,error=self.structural_validation(payload)
        if error:return error
        expected,editor=checked
        if not valid_text(rid,100):return 400,{'error':'invalid_row_id'}
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            rev=self.revision(db)
            if rev!=expected:return 409,{'error':'revision_conflict','revision':rev}
            row=db.execute('SELECT id,position FROM rows WHERE id=?',(rid,)).fetchone()
            if row is None:return 404,{'error':'not_found'}
            cells=[dict(c) for c in db.execute('SELECT c.*,k.name AS column_name,k.position AS column_position FROM cells c JOIN columns k ON c.col=k.id WHERE row_id=? ORDER BY k.position',(rid,))]
            details={'operation':'delete_row','row':dict(row),'cells':cells}
            db.execute('DELETE FROM cells WHERE row_id=?',(rid,))
            db.execute('DELETE FROM rows WHERE id=?',(rid,))
            self.audit(db,rev+1,rid,None,None,None,editor,now(),details)
            return 200,{'revision':rev+1,'deleted_row_id':rid}

    def delete_column(self,col,payload):
        checked,error=self.structural_validation(payload)
        if error:return error
        expected,editor=checked
        if type(col) is not int or not 0<=col<2**53:return 400,{'error':'invalid_column_id'}
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            rev=self.revision(db)
            if rev!=expected:return 409,{'error':'revision_conflict','revision':rev}
            column=db.execute('SELECT id,position,name FROM columns WHERE id=?',(col,)).fetchone()
            if column is None:return 404,{'error':'not_found'}
            if db.execute('SELECT count(*) FROM columns').fetchone()[0]<=1:return 400,{'error':'last_column'}
            cells=[dict(c) for c in db.execute('SELECT c.*,r.position AS row_position FROM cells c JOIN rows r ON c.row_id=r.id WHERE col=? ORDER BY r.position',(col,))]
            details={'operation':'delete_column','column':dict(column),'cells':cells}
            db.execute('DELETE FROM cells WHERE col=?',(col,))
            db.execute('DELETE FROM columns WHERE id=?',(col,))
            self.audit(db,rev+1,'@column',col,column['name'],None,editor,now(),details)
            return 200,{'revision':rev+1,'deleted_column_id':col}

def make_handler(store, token, origin, html_path):
    scripts=re.findall(rb'<script>(.*?)</script>',html_path.read_bytes(),re.S)
    script_policy=' '.join("'sha256-"+base64.b64encode(hashlib.sha256(s).digest()).decode()+"'" for s in scripts)
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):
            pass  # Do not log authorization headers or shared-link tokens.
        def reply(self,status,data,content_type='application/json; charset=utf-8'):
            raw=data if isinstance(data,bytes) else json.dumps(data,ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header('Content-Type',content_type)
            self.send_header('Content-Length',str(len(raw)))
            self.send_header('Cache-Control','no-store')
            self.send_header('X-Content-Type-Options','nosniff')
            self.send_header('Referrer-Policy','no-referrer')
            self.send_header('Content-Security-Policy',"default-src 'none'; script-src "+script_policy+"; style-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'self'; form-action 'none'")
            self.end_headers();self.wfile.write(raw)
        def authorized(self):
            supplied=self.headers.get('X-Edit-Token','')
            if len(supplied)>256 or not hmac.compare_digest(supplied.encode('utf-8'),token.encode('ascii')):
                self.reply(401,{'error':'unauthorized'});return False
            source=self.headers.get('Origin')
            if source and source!=origin:
                self.reply(403,{'error':'origin_rejected'});return False
            return True
        def do_GET(self):
            path=urlsplit(self.path).path
            if path in ('/','/index.html'):
                return self.reply(200,html_path.read_bytes(),'text/html; charset=utf-8')
            if path=='/health':return self.reply(200,{'ok':True,'service':'optimization-table'})
            if path=='/api/summary':
                if not self.authorized():return
                summary_path=Path(store.path).parent/'summary.private.html'
                if not summary_path.is_file():return self.reply(404,{'error':'summary_unavailable'})
                return self.reply(200,{'html':summary_path.read_text(encoding='utf-8')})
            if path=='/api/table' and self.authorized():return self.reply(200,store.snapshot())
            if path!='/api/table':self.reply(404,{'error':'not_found'})
        def mutate(self,method):
            if not self.authorized():return
            if self.headers.get('Content-Type','').split(';')[0].strip()!='application/json':return self.reply(415,{'error':'json_required'})
            try:
                length=int(self.headers.get('Content-Length','0'))
                if not 0<length<=131072:raise ValueError('size')
                payload=json.loads(self.rfile.read(length))
                if not isinstance(payload,dict):raise ValueError('shape')
            except (ValueError,UnicodeDecodeError):return self.reply(400,{'error':'invalid_json'})
            path=urlsplit(self.path).path
            if method=='PATCH' and path=='/api/cell':status,data=store.edit(payload,self.headers.get('X-Table-Schema'))
            elif method=='POST' and path=='/api/rows':status,data=store.add(payload)
            elif method=='POST' and path=='/api/columns':status,data=store.add_column(payload)
            elif method=='DELETE' and re.fullmatch(r'/api/rows/[A-Za-z0-9_-]{1,100}',path):status,data=store.delete_row(path.rsplit('/',1)[1],payload)
            elif method=='DELETE' and re.fullmatch(r'/api/columns/[0-9]{1,16}',path):status,data=store.delete_column(int(path.rsplit('/',1)[1]),payload)
            else:status,data=404,{'error':'not_found'}
            self.reply(status,data)
        def do_PATCH(self):self.mutate('PATCH')
        def do_POST(self):self.mutate('POST')
        def do_DELETE(self):self.mutate('DELETE')
        def setup(self):
            super().setup();self.connection.settimeout(15)
    return Handler

def main():
    ap=argparse.ArgumentParser();ap.add_argument('--data-dir',type=Path,required=True);ap.add_argument('--port',type=int,default=19528);ap.add_argument('--origin',default='https://94.74.91.208:9527');args=ap.parse_args()
    os.umask(0o077)
    token=(args.data_dir/'edit-token').read_text().strip()
    if len(token)<32:raise SystemExit('Invalid edit token')
    store=Store(args.data_dir/'table.sqlite3')
    server=ThreadingHTTPServer(('127.0.0.1',args.port),make_handler(store,token,args.origin,Path(__file__).parent/'index.html'))
    server.daemon_threads=True;server.serve_forever()

if __name__=='__main__':main()
