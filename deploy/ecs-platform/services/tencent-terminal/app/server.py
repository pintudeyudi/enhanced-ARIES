#!/usr/bin/env python3
"""Loopback-only Tencent terminal service with optional template-based creation."""
import argparse,hmac,json,mimetypes,os,re,signal,threading,time
from pathlib import Path
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from urllib.parse import urlsplit,parse_qsl
from provider import API,TTL,Error,TencentClient,Terminals,SandboxCreations,SandboxDeletions,TemplateDeletions,private,ident,integer
from sync_proxy import SyncProxy
ROOT=Path(__file__).resolve().parent
SESSION=r'[A-Za-z0-9_-]{1,128}'

def keys(data,allowed):
    if not isinstance(data,dict) or set(data)-allowed:raise Error('invalid_fields',400)

def cursor_query(method,path,query):
    if not query:return ''
    if method not in ('GET','HEAD') or not (path=='/api/sandboxes' or re.fullmatch(r'/api/terminals/'+SESSION,path)):
        raise Error('query_forbidden',400)
    if len(query)>4096:raise Error('invalid_cursor',400)
    try:items=parse_qsl(query,keep_blank_values=True,strict_parsing=True,encoding='utf-8',errors='strict',max_num_fields=2)
    except (ValueError,UnicodeError):raise Error('invalid_cursor',400) from None
    if len(items)!=1 or items[0][0]!='cursor':raise Error('query_forbidden',400)
    value=items[0][1]
    if len(value)>2048 or any(ord(ch)<32 or ord(ch)==127 for ch in value):raise Error('invalid_cursor',400)
    if path!='/api/sandboxes' and (not re.fullmatch(r'[0-9]{1,16}',value) or int(value)>1<<50):
        raise Error('invalid_cursor',400)
    return value

class Server(ThreadingHTTPServer):
    daemon_threads=True
    def __init__(self,address,terminals,token,origin,creations=None,deletions=None,sync_proxy=None,template_deletions=None):
        self.terminals,self.token,self.origin,self.creations=terminals,token,origin,creations
        self.deletions,self.sync_proxy=deletions,sync_proxy
        self.template_deletions=template_deletions
        super().__init__(address,Handler)
class Handler(BaseHTTPRequestHandler):
    def log_message(self,*_):pass
    def reply(self,data,status=200,ctype='application/json; charset=utf-8'):
        raw=data if isinstance(data,bytes) else json.dumps(data,ensure_ascii=False,allow_nan=False).encode()
        self.send_response(status)
        for k,v in {'Content-Type':ctype,'Content-Length':str(len(raw)),'Cache-Control':'no-store','X-Content-Type-Options':'nosniff','Referrer-Policy':'no-referrer','Content-Security-Policy':"default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'self'; base-uri 'none'; form-action 'none'"}.items():self.send_header(k,v)
        self.end_headers()
        if self.command!='HEAD':self.wfile.write(raw)
    def body(self):
        if self.headers.get('X-Aries-Console')!='1':raise Error('console_header_required',403)
        if self.headers.get_content_type()!='application/json':raise Error('json_required',415)
        if self.headers.get('Origin')!=self.server.origin or self.headers.get('Sec-Fetch-Site')=='cross-site':raise Error('cross_origin_forbidden',403)
        if self.headers.get('Transfer-Encoding'):raise Error('chunked_body_forbidden',400)
        try:n=int(self.headers.get('Content-Length','0'))
        except ValueError:raise Error('invalid_length',400)
        if not 0<=n<=131072:raise Error('request_too_large',413)
        try:
            def invalid_constant(_):raise ValueError('non-finite JSON number')
            d=json.loads(self.rfile.read(n) or b'{}',parse_constant=invalid_constant)
        except Exception:raise Error('invalid_json',400)
        if not isinstance(d,dict):raise Error('invalid_json_object',400)
        return d
    def do_GET(self):self.dispatch()
    def do_HEAD(self):self.dispatch()
    def do_POST(self):self.dispatch()
    def do_DELETE(self):self.dispatch()
    def dispatch(self):
        try:
            supplied=self.headers.get('X-Aries-Proxy-Token','')
            if not hmac.compare_digest(supplied.encode('utf-8'),self.server.token.encode('utf-8')):raise Error('authentication_required',401)
            u=urlsplit(self.path);path=u.path;t=self.server.terminals
            b=self.body() if self.command in ('POST','DELETE') else None
            cursor=cursor_query(self.command,path,u.query)
            if path.startswith('/api/template-sync/'):
                if self.server.sync_proxy is None:raise Error('template_sync_not_configured',503)
                upstream='/api/'+path.removeprefix('/api/template-sync/')
                if self.command=='POST':
                    if upstream=='/api/preview':
                        keys(b,{'template_id','build_id'})
                        ident(b.get('template_id'));ident(b.get('build_id'))
                    elif upstream=='/api/sync-jobs':
                        keys(b,{'request_id','plan_id'})
                        SandboxCreations.request_id(b.get('request_id'))
                        if not isinstance(b.get('plan_id'),str) or not re.fullmatch(r'[a-f0-9]{64}',b['plan_id']):raise Error('invalid_plan_id',400)
                    else:raise Error('not_found',404)
                method='GET' if self.command=='HEAD' else self.command
                return self.reply(self.server.sync_proxy.call(method,upstream,b),202 if self.command=='POST'and upstream=='/api/sync-jobs'else 200)
            if self.command in ('GET','HEAD'):
                if path=='/api/health':
                    with t.lock:pending=sum(s['state']=='unknown' for s in t.sessions.values())
                    return self.reply({'ok':True,'provider':'tencent','endpoint':API,'recovery_pending':pending})
                if path=='/api/sandboxes':
                    if self.server.creations is None:return self.reply(t.inventory(cursor))
                    return self.reply(t.inventory(cursor,self.server.creations.inventory_extra()))
                if path=='/api/templates':
                    if self.server.creations is None:
                        return self.reply({'provider':'tencent','enabled':False,'deletion_enabled':False,'reason':'未配置模板创建服务；现有沙箱连接不受影响','templates':[],'ttl':TTL})
                    return self.reply(self.server.creations.templates())
                m=re.fullmatch(r'/api/template-deletions/('+SESSION+r')',path)
                if m:
                    if self.server.template_deletions is None:raise Error('template_deletion_unavailable',503)
                    return self.reply(self.server.template_deletions.get(m[1]))
                m=re.fullmatch(r'/api/sandbox-deletions/('+SESSION+r')',path)
                if m:
                    if self.server.deletions is None:raise Error('sandbox_deletion_unavailable',503)
                    return self.reply(self.server.deletions.get(m[1]))
                m=re.fullmatch(r'/api/sandbox-operations/('+SESSION+r')',path)
                if m:
                    if self.server.creations is None:raise Error('tencent_template_credentials_unavailable',503)
                    return self.reply(self.server.creations.get(m[1]))
                m=re.fullmatch(r'/api/terminals/('+SESSION+r')',path)
                if m:
                    return self.reply(t.read(m[1],int(cursor or '0')))
                if path in ('/','/index.html','/app.js','/sync.js','/style.css'):
                    p=ROOT/'web'/('index.html' if path=='/' else path[1:]);ctype={'html':'text/html','js':'text/javascript','css':'text/css'}[p.suffix[1:]]
                    return self.reply(p.read_bytes(),ctype=ctype+'; charset=utf-8')
            if self.command=='POST':
                if path=='/api/template-deletions':
                    if self.server.template_deletions is None:raise Error('template_deletion_unavailable',503)
                    keys(b,{'template_id','confirm_template_id','request_id'})
                    tid=ident(b.get('template_id'));confirm=ident(b.get('confirm_template_id'))
                    if tid!=confirm:raise Error('template_confirmation_mismatch',400)
                    rid=SandboxCreations.request_id(b.get('request_id'))
                    return self.reply(self.server.template_deletions.create(tid,confirm,rid),202)
                if path=='/api/sandbox-deletions':
                    if self.server.deletions is None:raise Error('sandbox_deletion_unavailable',503)
                    keys(b,{'sandbox_id','confirm_sandbox_id','request_id'})
                    sid=ident(b.get('sandbox_id'));confirm=ident(b.get('confirm_sandbox_id'))
                    if sid!=confirm:raise Error('sandbox_confirmation_mismatch',400)
                    rid=SandboxCreations.request_id(b.get('request_id'))
                    return self.reply(self.server.deletions.create(sid,confirm,rid),202)
                if path=='/api/sandboxes':
                    # Embedders which omit the optional creation component keep
                    # their original read-only sandbox API surface.
                    if self.server.creations is None:raise Error('not_found',404)
                    keys(b,{'template_id','ttl_seconds','request_id'})
                    tid=ident(b.get('template_id'));ttl=integer(b.get('ttl_seconds',1800),300,3600)
                    rid=SandboxCreations.request_id(b.get('request_id'))
                    return self.reply(self.server.creations.create(tid,ttl,rid),202)
                if path=='/api/terminals':
                    keys(b,{'sandbox_id','cols','rows'})
                    sid=ident(b.get('sandbox_id'));cols=integer(b.get('cols',100),20,400);rows=integer(b.get('rows',30),5,200)
                    return self.reply(t.open(sid,cols,rows),201)
                m=re.fullmatch(r'/api/terminals/('+SESSION+r')/(input|resize)',path)
                if m:
                    if m[2]=='input':
                        keys(b,{'data'});data=b.get('data')
                        if not isinstance(data,str):raise Error('invalid_terminal_input',400)
                        try:size=len(data.encode('utf-8'))
                        except UnicodeError:raise Error('invalid_terminal_input',400) from None
                        if size>65536:raise Error('invalid_terminal_input',400)
                        return self.reply(t.write(m[1],data))
                    keys(b,{'cols','rows'});cols=integer(b.get('cols'),20,400);rows=integer(b.get('rows'),5,200)
                    return self.reply(t.resize(m[1],cols,rows))
            if self.command=='DELETE':
                keys(b,set());m=re.fullmatch(r'/api/terminals/('+SESSION+r')',path)
                if m:return self.reply(t.close(m[1]))
            raise Error('not_found',404)
        except Error as e:self.reply({'error':e.code},e.status)
        except (BrokenPipeError,ConnectionResetError):pass
        except Exception:self.reply({'error':'internal_error'},500)

def scrub_routing_environment():
    # Route and credentials come only from this service's private config.
    # E2B SDK/environment values inherited from other vendors must not win.
    proxy_names={'HTTP_PROXY','HTTPS_PROXY','ALL_PROXY','http_proxy','https_proxy','all_proxy'}
    for key in tuple(os.environ):
        if key.startswith('E2B_') or key in proxy_names:
            os.environ.pop(key,None)

def main():
    ap=argparse.ArgumentParser();ap.add_argument('--config',required=True);ap.add_argument('--state',required=True);ap.add_argument('--proxy-token-file',required=True);ap.add_argument('--port',type=int,default=19530);ap.add_argument('--origin',default='https://8.222.193.197');a=ap.parse_args()
    os.umask(0o077)
    scrub_routing_environment()
    from importlib.metadata import version
    if version('e2b')!='2.58.0':raise RuntimeError('SDK version mismatch')
    token=private(a.proxy_token_file).read_text().strip()
    if not re.fullmatch(r'[A-Za-z0-9_-]{32,512}',token):raise RuntimeError('invalid proxy token')
    client=TencentClient(a.config);t=Terminals(client,a.state);creations=SandboxCreations(client,a.state)
    deletions=SandboxDeletions(client,a.state,t);sync_proxy=SyncProxy(Path(a.config).parent/'sync-proxy-token')
    template_deletions=TemplateDeletions(client,a.state,creations)
    server=Server(('127.0.0.1',a.port),t,token,a.origin,creations,deletions,sync_proxy,template_deletions);stop=threading.Event()
    def reap():
        while not stop.wait(30):t.reap_idle()
    def shutdown(*_):stop.set();threading.Thread(target=server.shutdown,daemon=True).start()
    signal.signal(signal.SIGTERM,shutdown);signal.signal(signal.SIGINT,shutdown)
    threading.Thread(target=reap,daemon=True).start()
    try:server.serve_forever(poll_interval=.3)
    finally:stop.set();template_deletions.shutdown();deletions.shutdown();creations.shutdown();t.shutdown();server.server_close()
if __name__=='__main__':main()
