"""Display-only shared gray catalog. Execution keeps fresh exact resolution."""
from collections import deque
from copy import deepcopy
import json
from pathlib import Path
import threading
import time

TTL_SECONDS = 300
GET_INTERVAL = 1.0
COOLDOWN_SECONDS = 60
FINAL = {'completed','passed','failed','cancelled','interrupted','partial','needs_attention'}
_DIRECTORIES = {}
_DIRECTORIES_LOCK = threading.Lock()

class RateLimited(Exception): pass
class Paused(Exception): pass


def active_runs(state_dir):
    """Bounded local check; an unknown/incomplete ledger defers catalog traffic."""
    root = Path(state_dir)/'runs'
    try:
        for i,p in enumerate(root.glob('*/run.json')):
            if i >= 10000 or p.is_symlink() or p.stat().st_size > 16<<20:
                return True
            if json.loads(p.read_bytes()).get('status') not in FINAL:
                return True
    except (OSError,ValueError,TypeError,AttributeError):
        return True
    return False


class Directory:
    def __init__(self, provider, *, busy=lambda:False, clock=time.monotonic, sleep=time.sleep):
        self.provider, self.busy = provider, busy
        self.clock, self.sleep = clock, sleep
        self.lock = threading.Lock()
        self.rows, self.checked, self.details, self.pins = {}, {}, {}, {}
        self.pending = deque()
        self.loading = False
        self.completed_at = None
        self.retry_at = self.next_get_at = 0.0
        self.last_error = ''
        self.partial = False
        for definitions in (provider.templates,provider.native_templates):
            for arch,p in definitions.items():
                if arch not in ('x86','arm'):continue
                key = (p['template_id'],p['build_id']);self.pins[key]=arch
                self.rows[key] = {
                    'id':p['template_id'],'template_id':p['template_id'],'build_id':p['build_id'],
                    'architecture':arch,'name':p.get('name') or p['template_id'],
                    'cpu_count':p['cpu_count'],'memory_mb':p['memory_mb'],'image':p['image'],
                    'ready':False,'status':'configured_unverified','catalog_verified':False,
                    'supported_profiles':['resources']+(['harness'] if (p['cpu_count'],p['memory_mb'])==(4,8192) else [])}

    def _notice(self):
        if self.last_error == 'upstream_rate_limited' and self.clock() < self.retry_at:
            return '模板服务限流，冷却后继续更新目录；已有模板可选择，运行前重新核验。'
        if self.last_error == 'active_run':
            return '有用例正在排队或运行，目录后台更新已暂缓；已有模板可选择，运行前重新核验。'
        if self.loading:
            return '模板目录正在后台更新；先显示已配置或已读取的模板，运行前重新核验。'
        if self.last_error:
            return '部分模板目录暂未更新成功，保留已有信息；运行前重新核验。'
        if self.partial:
            return '已更新本次返回的模板；上游列表可能分页，目录不代表完整清单，运行前重新核验。'
        return '模板目录已缓存，运行前仍会重新核验所选模板和 Build。'

    def snapshot(self, arch):
        with self.lock:
            now=self.clock()
            due = bool(self.pending) or self.completed_at is None or now-self.completed_at >= TTL_SECONDS
            if not self.loading and now>=self.retry_at and due:
                self.loading=True
                threading.Thread(target=self._refresh,name='gray-catalog-refresh',daemon=True).start()
            notice=self._notice()
            rows=deepcopy([r for r in self.rows.values() if r['architecture']==arch])
            for row in rows:
                key=(row['template_id'],row['build_id'])
                row.update(catalog_notice=notice,catalog_loading=self.loading,
                           catalog_stale=key not in self.checked or now-self.checked[key]>=TTL_SECONDS)
            return rows

    def _invalidate(self,tid,bid,code):
        with self.lock:
            for key,row in self.rows.items():
                if key[0]==tid and (bid is None or key[1]==bid):
                    row.update(ready=False,available=False,status='unavailable',catalog_verified=False,reason=code)
                    self.checked.pop(key,None)

    def _definite_invalid(self):
        last=getattr(getattr(self.provider,'_request_context',None),'last',None) or {}
        return last.get('http_status') in (200,404,410)

    def _refresh(self):
        provider=self.provider;request=provider._request;had_error=False
        def limited(method,path,*args,**kwargs):
            if method!='GET':raise ValueError('catalog_only_allows_get')
            if self.busy():raise Paused('active_run')
            delay=self.next_get_at-self.clock()
            if delay>0:self.sleep(delay)
            if self.busy():raise Paused('active_run')
            self.next_get_at=self.clock()+GET_INTERVAL
            status,value=request(method,path,*args,**kwargs)
            if status==429:raise RateLimited('upstream_rate_limited')
            return status,value
        provider._request=limited
        try:
            catalog=provider._template_catalog
            if not self.pending:
                listing=catalog._list()
                # Current Builds and configured exact pins, never all history.
                self.pending.extend((tid,row.get('buildID')) for tid,row in listing.items())
                listed={tid for tid,_ in self.pending}
                for tid in reversed(list(dict.fromkeys(k[0] for k in self.pins))):
                    if tid not in listed:self.pending.appendleft((tid,None))
                # Pin templates get priority once per scan; interrupted scans keep
                # their cursor and verified rows rather than restarting at pins.
                self.pending=deque(sorted(self.pending,key=lambda x:0 if any(k[0]==x[0] for k in self.pins) else 1))
                with self.lock:self.partial=len(listing)>=100
            while self.pending:
                if self.busy():raise Paused('active_run')
                tid,list_bid=self.pending[0]
                try:
                    cached=self.details.get(tid)
                    if cached and self.clock()-cached[0]<TTL_SECONDS:
                        detail=cached[1]
                    else:
                        detail=catalog._detail(tid);self.details[tid]=(self.clock(),detail)
                        api_arch={'x86_64':'x86','arm64':'arm'}.get(detail.get('arch'))
                        with self.lock:
                            for key,row in self.rows.items():
                                if key[0]==tid and row['architecture']!=api_arch:
                                    row.update(ready=False,available=False,status='architecture_changed',catalog_verified=False,
                                               reason='模板架构已改变，请重新选择正确环境')
                                    self.checked.pop(key,None)
                    bids=[bid for (pid,bid) in self.pins if pid==tid]
                    current=detail.get('buildID') or list_bid
                    if current and current not in bids:bids.append(current)
                    if not bids:bids=catalog._build_ids(detail)[:1]
                    for bid in bids:
                        key=(tid,bid)
                        if key in self.checked and self.clock()-self.checked[key]<TTL_SECONDS:continue
                        try:
                            row=catalog._row(catalog._build(detail,bid))
                            row.update(id=row['template_id'],catalog_verified=True,available=True)
                            with self.lock:self.rows[key]=row;self.checked[key]=self.clock()
                        except (RateLimited,Paused):raise
                        except Exception as exc:
                            had_error=True
                            if self._definite_invalid():self._invalidate(tid,bid,getattr(exc,'code','template_readback_invalid'))
                    self.pending.popleft()
                except (RateLimited,Paused):raise
                except Exception as exc:
                    had_error=True
                    if self._definite_invalid():self._invalidate(tid,None,getattr(exc,'code','template_readback_invalid'))
                    self.pending.popleft()
            with self.lock:
                self.completed_at=self.clock();self.last_error='partial_refresh' if had_error else '';self.retry_at=0.0
        except RateLimited:
            with self.lock:self.last_error='upstream_rate_limited';self.retry_at=self.clock()+COOLDOWN_SECONDS
        except Paused:
            with self.lock:self.last_error='active_run';self.retry_at=self.clock()+5
        except Exception:
            with self.lock:self.last_error='refresh_failed';self.retry_at=self.clock()+COOLDOWN_SECONDS
        finally:
            provider._request=request
            with self.lock:self.loading=False


def cached_rows(environment,config,provider_factory):
    if environment not in ('huawei-gray-x86','huawei-gray-arm'):raise ValueError('gray_catalog_environment')
    # Paths scope account/runtime; no secrets enter keys, responses or logs.
    key=tuple(str(config.get(k,'')) for k in ('gray_app_dir','gray_config','state_dir'))
    with _DIRECTORIES_LOCK:
        directory=_DIRECTORIES.get(key)
        if directory is None:
            directory=Directory(provider_factory(),busy=lambda:active_runs(config['state_dir']))
            _DIRECTORIES[key]=directory
    return directory.snapshot('arm' if environment=='huawei-gray-arm' else 'x86')
