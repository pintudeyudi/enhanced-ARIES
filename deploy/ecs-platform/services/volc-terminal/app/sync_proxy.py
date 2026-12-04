"""Fixed loopback bridge to the private gray-to-Volcengine sync worker."""
import http.client,json,re
from pathlib import Path
from provider import Error,private
class SyncProxy:
    def __init__(self,token_file):
        self.token_file=Path(token_file)
    def call(self,method,path,body=None):
        allowed=(method=='GET' and (path in ('/api/source-templates','/api/sync-jobs') or re.fullmatch(r'/api/sync-jobs/[A-Za-z0-9_-]{8,128}',path))) or (method=='POST' and path in ('/api/preview','/api/sync-jobs'))
        if not allowed:raise Error('sync_path_forbidden',400)
        try:token=private(self.token_file).read_text().strip()
        except (OSError,Error):raise Error('template_sync_not_configured',503) from None
        if not re.fullmatch(r'[A-Za-z0-9_-]{32,512}',token):raise Error('template_sync_not_configured',503)
        payload=json.dumps(body,ensure_ascii=False,allow_nan=False).encode() if body is not None else None
        c=http.client.HTTPConnection('127.0.0.1',19532,timeout=90)
        try:
            c.request(method,path,body=payload,headers={'X-Aries-Proxy-Token':token,'Content-Type':'application/json'})
            r=c.getresponse();raw=r.read((4<<20)+1)
            if len(raw)>4<<20:raise Error('template_sync_response_too_large')
            try:data=json.loads(raw)
            except Exception:raise Error('template_sync_invalid_response') from None
            if not isinstance(data,dict):raise Error('template_sync_invalid_response')
            if r.status>=300:
                code=data.get('error_code') or data.get('error')
                if not isinstance(code,str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}',code):code='template_sync_request_failed'
                raise Error(code,r.status if r.status in (400,401,403,404,409,422,429,502,503)else 502)
            return data
        except Error:raise
        except Exception:raise Error('template_sync_result_unconfirmed' if method=='POST'and path=='/api/sync-jobs' else 'template_sync_unreachable',502) from None
        finally:c.close()
