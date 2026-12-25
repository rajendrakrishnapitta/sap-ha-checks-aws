#!/usr/bin/env python3
"""Build assets offline, replay synthetic data, or collect via an approved SSM document."""
import argparse
import concurrent.futures
from datetime import datetime, timezone
import hashlib
import html
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from checks import evaluate, worst, LEVELS

HERE = Path(__file__).resolve().parent


def validate(c):
    def check(cond, field):
        if not cond:
            raise ValueError('Check configuration: ' + field)
    def match(pattern, key, obj=c):
        check(isinstance(obj[key],str) and re.fullmatch(pattern,obj[key]),key)
    check(set(c)=={'sid','hana_sid','account','region','hana_nr','ascs_nr','ers_nr',
                   'document','replication','resources','nodes'},'top-level keys')
    match(r'[0-9]{12}','account')
    match(r'[a-z]{2}-[a-z]+-[0-9]+','region')
    match(r'SapHaCheck-[a-zA-Z0-9_-]{2,80}','document')
    for key in ('sid','hana_sid'):
        match('[A-Z][A-Z0-9]{2}',key)
    for key in ('hana_nr','ascs_nr','ers_nr'):
        match('[0-9]{2}',key)
    check(c['ascs_nr']!=c['ers_nr'],'distinct ASCS and ERS instance numbers')
    check(c['replication'] in ('SYNC','SYNCMEM','ASYNC'),'replication')
    check(set(c['resources'])=={'hana','ascs','ers'},'resource keys')
    for k in c['resources']:
        match('[a-zA-Z0-9_.-]+',k,c['resources'])
    check(c['resources']['ascs']!=c['resources']['ers'],'distinct resources')
    nodes=c['nodes']
    check(6<=len(nodes)<=50,'6 to 50 nodes')
    for n in nodes:
        match(r'i-(?:[0-9a-f]{8}|[0-9a-f]{17})','id',n)
        match(r'[a-z0-9][a-z0-9-]{0,62}','host',n)
        check(n['role'] in ('hana','central','pas','aas'),'role')
        fields={'host','role','id'}
        if n['role'] in ('pas','aas'):
            fields.add('nr')
            match('[0-9]{2}','nr',n)
        check(set(n)==fields,'node fields')
    roles=[n['role'] for n in nodes]
    for role,total in [('hana',2),('central',2),('pas',1)]:
        check(roles.count(role)==total,'expected %d %s nodes'%(total, role))
    for key in ('id','host'):
        check(len({n[key] for n in nodes})==len(nodes),'unique '+key)


def fingerprint(c):
    script=(HERE/'probe.py').read_bytes()
    return hashlib.sha256(script+json.dumps(c,sort_keys=True).encode()).hexdigest()


def document(c):
    validate(c)
    src=(HERE/'probe.py').read_text(encoding='utf-8')
    code=src+'\ncollect('+repr(dict(c,revision=fingerprint(c)))+')\n'
    action="set -eu\n/usr/bin/python3 -I - <<'PY_HA'\n"+code+"PY_HA\n"
    return {'schemaVersion':'2.2','description':'Fixed local SAP HA observations for '+c['sid'],
            'mainSteps':[{'action':'aws:runShellScript','name':'observe',
                'precondition':{'StringEquals':['platformType','Linux']},
                'inputs':{'timeoutSeconds':'100','runCommand':[action]}}]}


def policy(c):
    base=':{}:{}:'.format(c['region'],c['account'])
    targets=['arn:aws:ssm'+base+'document/'+c['document']]
    targets+=['arn:aws:ec2'+base+'instance/'+n['id'] for n in c['nodes']]
    return {'Version':'2012-10-17','Statement':[
        {'Effect':'Allow','Action':'ssm:SendCommand','Resource':targets},
        {'Effect':'Allow','Action':['ec2:DescribeInstanceStatus','ssm:GetCommandInvocation'],
         'Resource':'*','Condition':{'StringEquals':{'aws:RequestedRegion':c['region']}}}]}


def aws(c,*args):
    cmd=['aws','--region',c['region'],'--output','json','--no-cli-pager',
         '--cli-connect-timeout','4','--cli-read-timeout','8',*args]
    try:
        result=subprocess.run(cmd,capture_output=True,timeout=18,check=False,
                              env=dict(os.environ,AWS_MAX_ATTEMPTS='1',AWS_CLI_AUTO_PROMPT='off'))
    except (subprocess.TimeoutExpired,OSError):
        raise RuntimeError('AWS CLI missing or timed out') from None
    if result.returncode:
        match=re.search(rb'\(([A-Za-z0-9.]+)\)',result.stderr)
        raise RuntimeError(args[1]+': '+(match[1].decode() if match else 'AWS CLI failed'))
    return json.loads(result.stdout)


def live(c):
    validate(c)
    if c['account']=='000000000000' or any(n['id'].startswith('i-0000000000000000') for n in c['nodes']):
        raise ValueError('Replace all example identifiers first')
    if aws(c,'sts','get-caller-identity')['Account']!=c['account']:
        raise ValueError('AWS account mismatch. No probes sent.')
    ids=[n['id'] for n in c['nodes']]
    ec2, obs, errors = {}, {}, {}
    try:
        statuses=aws(c,'ec2','describe-instance-status','--include-all-instances',
                     '--instance-ids',*ids)['InstanceStatuses']
        ec2={row['InstanceId']:row for row in statuses}
    except (RuntimeError,KeyError,ValueError) as exc:
        errors['aws']=str(exc)
    # One command ID for this run only. Never reuse output from previous runs.
    try:
        cmd=aws(c,'ssm','send-command','--document-name',c['document'],'--document-version','1',
                '--timeout-seconds','60','--max-concurrency','100%','--max-errors','100%',
                '--instance-ids',*ids)['Command']['CommandId']
    except (KeyError,RuntimeError,ValueError) as exc:
        errors.update({n['host']:'SSM dispatch failed: '+str(exc) for n in c['nodes']})
        return evaluate(c,ec2,obs,errors)
    deadline=time.monotonic()+165

    def poll(n):
        while time.monotonic()<deadline:
            try:
                r=aws(c,'ssm','get-command-invocation','--command-id',cmd,
                      '--instance-id',n['id'])
            except RuntimeError as exc:
                if not any(e in str(exc) for e in ('InvocationDoesNotExist','Throttl')):
                    raise
            else:
                if r.get('Status')=='Success':
                    if (r.get('CommandId')!=cmd or r.get('InstanceId')!=n['id']
                            or r.get('ResponseCode')!=0):
                        raise RuntimeError('Inconsistent SSM invocation')
                    d=json.loads(r['StandardOutputContent'])
                    if not isinstance(d,dict) or d.get('revision')!=fingerprint(c):
                        raise RuntimeError('Invalid probe or stale SSM document revision')
                    return d
                if r.get('Status') not in ('Pending','InProgress','Delayed'):
                    raise RuntimeError('SSM status '+str(r.get('Status')))
            time.sleep(4)
        raise RuntimeError('SSM collection deadline exceeded')

    time.sleep(2)
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        jobs={pool.submit(poll,n):n['host'] for n in c['nodes']}
        for job in concurrent.futures.as_completed(jobs):
            host=jobs[job]
            try:
                obs[host]=job.result()
            except (ValueError,KeyError,RuntimeError,TypeError) as exc:
                errors[host]=str(exc) if isinstance(exc,RuntimeError) else 'Invalid or truncated SSM output'
    rows=evaluate(c,ec2,obs,errors)
    if errors.get('aws'):
        rows.append(dict(layer='Collection',check='EC2 status',status='UNKNOWN',detail=errors['aws']))
    return rows


def write(path,text):
    path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent,mode='w',encoding='utf-8',delete=False) as f:
        f.write(text)
    os.replace(f.name,path)


def dump(obj):
    return json.dumps(obj,indent=2,ensure_ascii=False)+'\n'


def page(report):
    esc=html.escape
    rows=report['checks']
    banner='SIMULATION / '+report['mode'].upper() if report['mode']!='live' else 'LIVE SAMPLE'
    def pill(status):
        return '<b class="'+status+'">'+status+'</b>'
    title=esc(report['sid'])+'  /  '+esc(report['region'])
    out='''<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>SAP availability checks</title><style>
body{margin:0;background:#f0f4f7;color:#162e43;font:15px/1.5 system-ui,sans-serif}
main{max-width:1050px;margin:auto;padding:26px 5%}
header{border-top:5px solid #12a999;background:#102d43;color:white;padding:26px 30px;border-radius:10px}
h1{font-size:clamp(22px,4vw,34px);margin:8px 0}small{letter-spacing:.1em;color:#92e4da;font-weight:700}
b{font:700 12px system-ui;padding:5px 9px;border-radius:5px;display:inline-block}
.OK{color:#075949;background:#d5f5e9}.UNKNOWN{color:#46407e;background:#ece9ff}
.WARNING{color:#754212;background:#ffedc4}.CRITICAL{color:#9b2338;background:#ffe0e4}
h2{font-size:18px;margin:24px 0 8px}section{border-radius:8px;overflow:hidden}
article{display:grid;grid-template-columns:112px minmax(160px,26%) 1fr;gap:8px;background:white;
border-bottom:1px solid #e1e9ee;align-items:center;padding:12px 16px;overflow-wrap:anywhere}
strong{font-weight:600}footer{font-size:13px;margin-top:22px;color:#435e70}
@media(max-width:620px){article{grid-template-columns:100px 1fr}article div:last-child{grid-column:1/-1}header{padding:18px}}
</style><main><header><small>'''+banner+' &nbsp; • &nbsp; SAP ON AWS</small><h1>'+title+' &nbsp; '+pill(report['status'])+'</h1>'
    out+=esc(report['utc'])+' &nbsp; · &nbsp; '+str(len(rows))+' checks &nbsp; · &nbsp; '+str(sum(r['status']!='OK' for r in rows))+' need review</header>'
    tips={'HANA':'Compare primary and secondary roles with both cluster views. Check the peer site and replication state before any intervention.',
          'Application':'Check dispatcher availability and remaining capacity by zone. Confirm logon group or load balancer registration.',
          'Central services':'Confirm the ASCS and ERS resource owners, enqueue processes and replication link.',
          'AWS':'Review EC2 status, scheduled events and affected zones.',
          'Collection':'Check SSM, role permissions, document revision and time of last successful sample.'}
    for layer in sorted(dict.fromkeys(r['layer'] for r in rows),
                        key=lambda k: -list(LEVELS).index(worst([r for r in rows if r['layer']==k]))):
        out+='<h2>'+esc(layer)+'</h2><section>'
        for r in sorted((r for r in rows if r['layer']==layer),key=lambda x:x['status']=='OK'):
            out+='<article><div>'+pill(r['status'])+'</div><strong>'+esc(r['check'])+'</strong><div>'+esc(r['detail'])+'</div></article>'
        if any(r['status']!='OK' and r['layer']==layer for r in rows):
            out+='<p>'+esc(tips.get(layer,''))+'</p>'
        out+='</section>'
    return out+'<footer>Point-in-time checks only. Verify the timestamp. No failover was performed. UNKNOWN means evidence was unavailable.</footer></main></html>'


def main():
    os.umask(0o077)
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('mode',choices=['demo','build','live'])
    ap.add_argument('--config',type=Path)
    ap.add_argument('--out',type=Path)
    ap.add_argument('--scenario',choices=['healthy','degraded','unknown','failover'],default='healthy')
    args=ap.parse_args()
    if args.mode!='demo' and args.scenario!='healthy':
        ap.error('--scenario is restricted to demo')
    if args.mode!='demo' and not args.config:
        ap.error('build and live require --config')
    if args.mode=='demo' and args.config:
        ap.error('demo uses the example inventory only')
    target=args.out or Path({'demo':'demo-'+args.scenario,'build':'build','live':'reports'}[args.mode])
    c={}
    try:
        c=json.loads((args.config or HERE/'landscape.example.json').read_text())
        validate(c)
        if args.mode=='build':
            write(target/'document.json',dump(document(c)))
            write(target/'runner-policy.json',dump(policy(c)))
            print('Offline assets written to',target)
            return 0
        if args.mode=='demo':
            from simulate import sample
            rows=evaluate(c,*sample(c,args.scenario))
        else:
            rows=live(c)
    except Exception as exc:
        msg=str(exc) if isinstance(exc,(RuntimeError,ValueError,OSError)) else type(exc).__name__
        if args.mode=='build':
            print('Invalid build:',msg,file=sys.stderr)
            return 3
        rows=[dict(layer='Collection',check='Run incomplete',status='UNKNOWN',detail=msg)]
    c=c if isinstance(c,dict) else {}
    report={'mode':args.scenario if args.mode=='demo' else 'live',
            'utc':datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'sid':str(c.get('sid','?')),'region':str(c.get('region','?')),
            'status':worst(rows),'checks':rows}
    write(target/'report.json',dump(report))
    write(target/'report.html',page(report))
    print(report['mode'],report['utc'],report['sid'],report['status'],len(rows),'checks',target)
    for r in rows:
        if r['status']!='OK':
            print(r['status'],r['layer'],r['check'],r['detail'])
    return LEVELS[report['status']]


if __name__=='__main__':
    sys.exit(main())
