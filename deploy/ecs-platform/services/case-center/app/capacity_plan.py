"""Operator-pinned per-request allocation; no global provider default is changed."""
import hashlib,json,re
from pathlib import Path

class PlanError(ValueError):pass

def options(run, config, source_file_sha256):
    if run.get('environment')!='tencent' or run.get('mode')!='replay':return None
    pin=config.get('tencent_instance_resource_plan')
    if pin is None:return None
    if not isinstance(pin,dict) or set(pin)!={'path','sha256'}:raise PlanError('resource_plan_pin_invalid')
    p=Path(pin['path'])
    if (not p.is_absolute() or p.is_symlink() or not p.is_file() or p.stat().st_size>1<<20
            or not re.fullmatch('[a-f0-9]{64}',str(pin.get('sha256','')))):
        raise PlanError('resource_plan_file_invalid')
    raw=p.read_bytes()
    if hashlib.sha256(raw).hexdigest()!=pin['sha256']:raise PlanError('resource_plan_digest_mismatch')
    plan=json.loads(raw)
    if plan.get('schema')!='aries-tencent-instance-resource-plan/v1' or not isinstance(plan.get('bindings'),list):raise PlanError('resource_plan_shape_invalid')
    ids=[r.get('request_id') for r in plan['bindings'] if isinstance(r,dict)]
    if len(ids)!=len(plan['bindings']) or len(ids)!=len(set(ids)):raise PlanError('resource_plan_duplicate_request')
    found=[r for r in plan['bindings'] if r['request_id']==run.get('request_id')]
    if not found:return None
    if len(found)!=1:raise PlanError('resource_plan_ambiguous_request')
    row=found[0]
    expected={'case_id':run.get('case_id'),'recording_id':run.get('recording_id'),
              'template_id':run.get('template_id'),'build_id':run.get('build_id'),
              'source_file_sha256':source_file_sha256}
    if any(row.get(k)!=v for k,v in expected.items()):raise PlanError('resource_plan_run_binding_mismatch')
    if plan.get('enabled') is not True:raise PlanError('resource_plan_not_enabled')
    if plan.get('basis') != 'explicit_capacity_sufficiency':raise PlanError('resource_plan_basis_invalid')
    value=row.get('instance_resources')
    keys={'cpu_count','memory_mb','storage','architecture','target_image','target_configuration_sha256'}
    if (not isinstance(value,dict) or set(value)!=keys or value.get('cpu_count')!=4 or value.get('memory_mb')!=8192
            or value.get('architecture')!='x86_64' or value.get('storage') not in ('1Gi','5Gi','10Gi','20Gi')
            or not re.fullmatch('[a-f0-9]{64}',str(value.get('target_configuration_sha256','')))
            or not isinstance(value.get('target_image'),str) or not re.search(r'@sha256:[a-f0-9]{64}$',value['target_image'])):
        raise PlanError('resource_plan_allocation_invalid')
    budget=row.get('minimum_free_bytes');inode=row.get('minimum_free_inodes')
    if type(budget) is not int or not 0<budget<=20*(1<<30) or type(inode) is not int or not 0<inode<=10000000:raise PlanError('resource_plan_budget_invalid')
    cloud=Path(config.get('cloud_app_dir',''))/'cloud.py'
    if not cloud.is_absolute() or not cloud.is_file() or hashlib.sha256(cloud.read_bytes()).hexdigest()!=plan.get('private_cloud_sha256'):raise PlanError('resource_plan_cloud_mismatch')
    return {'instance_resources':value,'minimum_free_bytes':budget,'minimum_free_inodes':inode,
            'plan_sha256':pin['sha256'],'request_id':row['request_id'],'basis':plan['basis'],
            'source_disk_capacity_bytes':row.get('source_disk_capacity_bytes'),
            'disk_capacity_equal':False}

GUEST_FACTS=r'''
import errno,json,os,re,subprocess
from pathlib import Path

def read(path,limit=4096):
 try:
  p=Path(path);value=p.read_text()[:limit].strip();return {'available':True,'value':value}
 except OSError as e:return {'available':False,'errno':e.errno}
 except Exception:return {'available':False,'errno':None}
def integer(path):
 r=read(path,128)
 if r.get('available'):
  try:r['value']=int(r['value'])
  except ValueError:r={'available':False,'errno':None}
 return r
mounts=[]
for line in Path('/proc/self/mountinfo').read_text().splitlines():
 fields=line.split();sep=fields.index('-')
 def unescape(s):return re.sub(r'\\([0-7]{3})',lambda m:chr(int(m[1],8)),s)
 mounts.append({'id':int(fields[0]),'device':fields[2],'root':unescape(fields[3]),'point':unescape(fields[4]),'fs':fields[sep+1],'super_options':fields[sep+3].split(',')})
filesystems=[]
for requested in ('/','/tmp','/workspace','/opt'):
 p=Path(requested)
 while not p.exists():p=p.parent
 actual=str(p.resolve());s=os.statvfs(actual);st=os.stat(actual)
 candidates=[m for m in mounts if actual==m['point'] or actual.startswith(m['point'].rstrip('/')+'/')]
 m=max(candidates,key=lambda v:len(v['point']))
 filesystems.append({'requested_path':requested,'observed_path':actual,'device':st.st_dev,'mount_id':m['id'],'mountpoint':m['point'],'filesystem':m['fs'],
 'total_bytes':s.f_blocks*s.f_frsize,'available_bytes':s.f_bavail*s.f_frsize,'free_inodes':s.f_favail,'total_inodes':s.f_files})
status={}
for line in Path('/proc/self/status').read_text().splitlines():
 if line.startswith('Cpus_allowed_list:'):status['cpus_allowed_list']=line.split(':',1)[1].strip()
mem={}
for line in Path('/proc/meminfo').read_text().splitlines():
 k,v=line.split(':',1)
 if k in ('MemTotal','MemAvailable'):mem[k+'_kib']=int(v.split()[0])
try:
 n=subprocess.run(['nproc'],capture_output=True,timeout=5);nproc=int(n.stdout.strip()) if n.returncode==0 else None
except Exception:nproc=None
members={}
for line in Path('/proc/self/cgroup').read_text().splitlines():
 _,ctrl,path=line.split(':',2)
 for name in ctrl.split(','):members[name]=path
limits=[]
for controller,names in [('cpu',['cpu.cfs_quota_us','cpu.cfs_period_us']),('memory',['memory.limit_in_bytes'])]:
 entry={'controller':controller,'membership':members.get(controller),'mount_found':False,'observations':[]}
 for m in mounts:
  if m['fs']!='cgroup' or controller not in m['super_options'] or controller not in members:continue
  member=members[controller];root=m['root']
  if not (member==root or member.startswith(root.rstrip('/')+'/')):continue
  target=Path(m['point'])/member[len(root):].lstrip('/');boundary=Path(m['point'])
  if boundary!=target and boundary not in target.parents:continue
  entry.update(mount_found=True,mount_id=m['id'],mountpoint=m['point'])
  for _ in range(32):
   entry['observations'].append({'path':str(target),**{name:integer(target/name) for name in names}})
   if target==boundary:break
   target=target.parent
  break
 limits.append(entry)
print(json.dumps({'schema':'aries-guest-resource-boundary/v1','machine':os.uname().machine,'nproc':nproc,
 'sched_affinity_count':len(os.sched_getaffinity(0)) if hasattr(os,'sched_getaffinity') else None,
 'proc_status':status,'proc_meminfo':mem,'cgroup_v1':limits,'filesystems':filesystems,
 'scope':'read-only visible guest boundaries, not host hardware equivalence'}))
'''

def validate_guest(facts, allocation):
    if not isinstance(facts,dict) or facts.get('schema')!='aries-guest-resource-boundary/v1':raise PlanError('guest_resource_facts_invalid')
    if facts.get('machine')!=allocation['instance_resources']['architecture']:raise PlanError('guest_architecture_mismatch')
    rows=facts.get('filesystems',[])
    if {r.get('requested_path') for r in rows}!={'/','/tmp','/workspace','/opt'} or len(rows)!=4:raise PlanError('guest_capacity_paths_incomplete')
    storage_bytes=int(allocation['instance_resources']['storage'][:-2])*(1<<30)
    for row in rows:
        if row.get('filesystem') in ('tmpfs','ramfs','devtmpfs') or not row.get('filesystem'):raise PlanError('guest_disk_replaced_by_memory_fs')
        if any(type(row.get(k)) is not int or row[k]<0 for k in ('total_bytes','available_bytes','free_inodes')):raise PlanError('guest_capacity_measurement_invalid')
        if row['total_bytes']<storage_bytes*95//100:raise PlanError('guest_storage_capacity_unconfirmed')
        if row['available_bytes']<allocation['minimum_free_bytes']:raise PlanError('guest_free_bytes_insufficient')
        if row['free_inodes']<allocation['minimum_free_inodes']:raise PlanError('guest_free_inodes_insufficient')
    expected=allocation['instance_resources']
    if type(facts.get('nproc')) is int and facts['nproc']<expected['cpu_count']:raise PlanError('guest_cpu_visibility_below_request')
    mem_total=(facts.get('proc_meminfo') or {}).get('MemTotal_kib')
    if type(mem_total) is int and mem_total*1024<expected['memory_mb']*(1<<20)*95//100:raise PlanError('guest_memory_visibility_below_request')
    for cgroup in facts.get('cgroup_v1',[]):
        for point in cgroup.get('observations',[]):
            quota=point.get('cpu.cfs_quota_us',{});period=point.get('cpu.cfs_period_us',{});memory=point.get('memory.limit_in_bytes',{})
            if (quota.get('available') and period.get('available') and type(quota.get('value')) is int and type(period.get('value')) is int
                    and quota['value']>=0 and period['value']>0 and quota['value']<expected['cpu_count']*period['value']):
                raise PlanError('guest_cpu_quota_below_request')
            if memory.get('available') and type(memory.get('value')) is int and 0<memory['value']<expected['memory_mb']*(1<<20):
                raise PlanError('guest_memory_cgroup_limit_below_request')
    return {'passed':True,'requested_storage':allocation['instance_resources']['storage'],
            'minimum_free_bytes':allocation['minimum_free_bytes'],'minimum_free_inodes':allocation['minimum_free_inodes'],
            'tmpfs_substitution':False,'cpu_memory_boundary_evidence_collected':True,
            'missing_measurements_remain_unavailable':True}
