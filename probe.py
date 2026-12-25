"""Embedded in the SSM document. Runs locally on Linux. No runtime parameters."""
import csv
import json
import os
import re
import shlex
import socket
import subprocess
import xml.etree.ElementTree as ET


def short(name):
    return name.split('.')[0].lower()


def run(args, sid=None):
    if sid:
        # The SAP user's login environment provides HANA libraries and PATH.
        cmd = ' '.join(shlex.quote(s) for s in args)
        args = ['runuser', '-l', sid.lower() + 'adm', '-c', cmd]
    try:
        proc = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              stdin=subprocess.DEVNULL, timeout=20, check=False)
        return proc.returncode, proc.stdout.decode('utf-8', 'replace')
    except (OSError, subprocess.TimeoutExpired):
        return -1, ''


def processes(sid, nr):
    rc, out = run(['/usr/sap/hostctrl/exe/sapcontrol', '-nr', nr,
                   '-function', 'GetProcessList'], sid)
    rows = {}
    header = False
    for fields in csv.reader(out.splitlines(), skipinitialspace=True):
        f = [s.strip() for s in fields]
        if not header:
            header = f[:3] == ['name', 'description', 'dispstatus']
        elif len(f) >= 3 and f[0]:
            rows.setdefault(f[0], []).append(f[2])
    return {'rc': rc, 'rows': rows}


def pairs(out):
    return {k.strip(): v.strip() for k, sep, v in
            (s.partition('=') for s in out.splitlines()) if sep}


def hana(cfg):
    sid = cfg['hana_sid']
    base = '/usr/sap/' + sid + '/HDB' + cfg['hana_nr']
    rc, out = run([base + '/exe/hdbnsutil', '-sr_state', '--sapcontrol=1'], sid)
    state = pairs(out) if rc == 0 else {}
    mode = state.get('mode', '').upper()
    if not mode and state.get('operation mode') == 'primary' and state.get('is source system') == 'true':
        mode = 'PRIMARY'
    data = {'mode': mode, 'site': state.get('site id', ''),
            'source': state.get('active primary site', ''), 'state_rc': rc}
    if data['mode'] == 'PRIMARY':
        settings = base + '/HDBSettings.sh'
        if not os.path.isfile(settings):
            settings = 'HDBSettings.sh'
        rc, out = run([settings, 'systemReplicationStatus.py',
                       '--sapcontrol=1'], sid)
        p = pairs(out)
        data.update(rc=rc, status=p.get('overall_replication_status', ''),
                    local=p.get('local_site_id', ''), sites={})
        for key, value in p.items():
            m = re.fullmatch(r'site/(\d+)/(REPLICATION_MODE|REPLICATION_STATUS|SOURCE_SITE_ID)', key)
            if m:
                data['sites'].setdefault(m[1], {})[m[2]] = value
    return data


def cluster(out):
    root = ET.fromstring(out)
    cm = root if root.tag in ('crm_mon','pacemaker-result') and root.find('summary') is not None else root.find('.//crm_mon')
    if cm is None:
        raise ValueError('Unsupported crm_mon schema')
    dc = cm.find('summary/current_dc')
    opts = cm.find('summary/cluster_options')
    if dc is None or opts is None:
        raise ValueError('Missing summary')
    members = {}
    for node in cm.findall('nodes/node'):
        attrs = node.attrib
        flags = [k for k in ('standby', 'maintenance', 'pending', 'unclean',
                             'shutdown', 'standby_onfail') if attrs.get(k) == 'true']
        if attrs.get('online') != 'true':
            flags.append('offline')
        members[short(attrs['name'])] = flags
    resources = []
    for res in cm.findall('resources//resource'):
        # A clone can have multiple primitives with the same base ID.
        owners = sorted(short(n.attrib['name']) for n in res.findall('node'))
        role = res.get('role', '')
        role = {'Master':'Promoted', 'Slave':'Unpromoted'}.get(role, role)
        bad = [k for k in ('blocked','failed','orphaned','failure_ignored')
               if res.get(k) == 'true']
        if res.get('managed') != 'true':
            bad.append('unmanaged')
        if res.get('active') != 'true' or not owners:
            bad.append('inactive')
        resources.append({'id': re.sub(r':\d+$', '', res.attrib['id']),
                          'role': role, 'nodes': owners, 'bad': bad,
                          'fence': res.get('resource_agent','').startswith('stonith:')})
    return {'dc': short(dc.get('name','')) if dc.get('present') == 'true' else '',
            'quorum': dc.get('with_quorum'), 'fencing': opts.get('stonith-enabled'),
            'maintenance': opts.get('maintenance-mode'), 'stop': opts.get('stop-all-resources'),
            'members': members, 'resources': resources,
            'failures': len(cm.findall('failures/*'))}


def collect(cfg):
    os.environ['PATH'] = '/usr/sbin:/usr/bin:/sbin:/bin'
    host = short(socket.gethostname())
    node = next(n for n in cfg['nodes'] if n['host'] == host)
    role = node['role']
    data = {'revision':cfg['revision'], 'host':host, 'role':role, 'id':node['id'], 'sid':cfg['sid']}
    if role in ('hana','central'):
        rc, out = run(['crm_mon','--one-shot','--inactive','--output-as=xml'])
        data['crm_rc'] = rc
        if rc == 0:
            try:
                data['crm'] = cluster(out)
            except (ET.ParseError, KeyError, ValueError):
                data['crm_rc'] = -2
    if role == 'hana':
        data['hsr'] = hana(cfg)
        data['db'] = processes(cfg['hana_sid'], cfg['hana_nr'])
    elif role == 'central':
        # Probe both instance numbers. Only the current owner is required to answer.
        for key in ('ascs','ers'):
            data[key] = processes(cfg['sid'], cfg[key + '_nr'])
    else:
        data['app'] = processes(cfg['sid'], node['nr'])
    print(json.dumps(data, separators=(',', ':')))
