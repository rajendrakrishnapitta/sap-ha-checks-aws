"""Evaluate one complete sampling round. Missing evidence never counts as OK."""
LEVELS = {'OK':0, 'WARNING':1, 'UNKNOWN':3, 'CRITICAL':2}


def worst(rows):
    return max((r['status'] for r in rows), key=list(LEVELS).index, default='UNKNOWN')


def process_check(proc, required):
    if not proc or not proc.get('rows'):
        return 'UNKNOWN', 'No process list. Check sapcontrol, user and instance number.'
    rows = proc['rows']
    missing = [' or '.join(group) for group in required
               if not any(name in rows for name in group)]
    bad = [name + ' ' + '/'.join(values) for name, values in rows.items()
           if not values or set(values) != {'GREEN'}]
    if missing or bad:
        return 'CRITICAL', ', '.join(['missing ' + s for s in missing] + bad)
    if proc.get('rc') not in (0, 3):
        return 'UNKNOWN', 'Unexpected sapcontrol exit code ' + str(proc.get('rc'))
    return 'OK', ', '.join(sorted(rows)) + ' GREEN'


def evaluate(cfg, ec2, observations, errors=None):
    rows = []
    errors = errors or {}
    nodes = {n['host']:n for n in cfg['nodes']}
    def group(*roles):
        return [h for h,n in nodes.items() if n['role'] in roles]
    db, cs, apps = group('hana'), group('central'), group('pas','aas')

    def add(layer, title, status, detail):
        rows.append(dict(layer=layer, check=title, status=status, detail=detail))

    zones, infrastructure, samples = {}, {}, {}
    for h,n in nodes.items():
        rec = ec2.get(n['id'], {})
        state = rec.get('InstanceState',{}).get('Name','unknown')
        health = [rec.get(k,{}).get('Status','unknown') for k in
                  ('SystemStatus','InstanceStatus')]
        if 'AttachedEbsStatus' in rec:
            health.append(rec['AttachedEbsStatus'].get('Status','unknown'))
        if rec.get('AvailabilityZone'):
            zones[h] = rec['AvailabilityZone']
        if state not in ('running','unknown') or 'impaired' in health:
            status = 'CRITICAL'
        elif state != 'running' or h not in zones or set(health) != {'ok'}:
            status = 'UNKNOWN'
        else:
            status = 'OK'
        infrastructure[h] = status
        add('AWS', h, status, ' · '.join([zones.get(h,'AZ unknown'),state,
            'system '+health[0], 'instance '+health[1]] +
            (['EBS '+health[2]] if len(health)>2 else [])) if rec else
            errors.get('aws','Missing EC2 record'))
        data = observations.get(h)
        if not data or any(data.get(k) != v for k,v in
                           [('host',h),('id',n['id']),('role',n['role']),('sid',cfg['sid'])]):
            add('Collection', h, 'UNKNOWN', errors.get(h,'Missing or mismatched host data'))
            samples[h] = {}
        else:
            samples[h] = data
    for label, hosts in [('HANA',db),('ASCS / ERS',cs),('PAS / AAS',apps)]:
        azs = {zones[h] for h in hosts if h in zones}
        missing = any(h not in zones for h in hosts)
        add('AWS', label+' placement', 'UNKNOWN' if missing else
            ('OK' if len(azs)>=2 else 'CRITICAL'), ', '.join(sorted(azs)) or 'No AZ data')

    def pacemaker(hosts, label):
        views = []
        for h in hosts:
            c = samples[h].get('crm')
            if not c:
                add(label, h+' cluster', 'UNKNOWN', 'crm_mon XML unavailable. Check Pacemaker and permissions.')
                continue
            views.append(c)
            issues = []
            if not c['dc'] or c['dc'] not in hosts or c['quorum'] != 'true':
                issues.append('DC or quorum missing')
            if set(c['members']) != set(hosts):
                issues.append('unexpected cluster membership')
            issues += [k+' '+','.join(v) for k,v in c['members'].items() if v]
            if c['maintenance'] != 'false' or c['stop'] != 'false':
                issues.append('maintenance or stop flag set or unknown')
            if c['fencing'] != 'true' or not any(r['fence'] and not r['bad']
                                                for r in c['resources']):
                issues.append('STONITH disabled or no active fencing resource')
            if c['failures']:
                issues.append(str(c['failures'])+' failed action(s)')
            issues += [r['id']+' '+','.join(r['bad']) for r in c['resources'] if r['bad']]
            add(label, h+' cluster', 'CRITICAL' if issues else 'OK',
                ' / '.join(issues) or 'DC '+c['dc']+' · quorum · fencing enabled · resources active')
        if not views:
            return []
        def summary(v):
            return (v['dc'],sorted((r['id'],r['role'],r['nodes']) for r in v['resources']))
        if len(views)==2 and summary(views[0])!=summary(views[1]):
            add(label,'Cluster agreement','CRITICAL','Node views disagree. Check transition or partition.')
        return views[0]['resources']

    def owned(resources, key, role):
        matches = [r for r in resources if r['id']==cfg['resources'][key] and r['role']==role]
        if len(matches)==1 and len(matches[0]['nodes'])==1 and not matches[0]['bad']:
            return matches[0]['nodes'][0]
        return None

    layer = 'HANA'
    dr = pacemaker(db, layer)
    states = {h:samples[h].get('hsr',{}) for h in db}
    for h in db:
        s = states[h]
        needed = [('hdbnameserver',)]
        if s.get('mode')=='PRIMARY':
            needed.append(('hdbindexserver',))
        add(layer,h+' processes',*process_check(samples[h].get('db'),needed))
    prim = [h for h,s in states.items() if s.get('mode')=='PRIMARY']
    summary = ', '.join(h+' '+(s.get('mode') or 'unknown') for h,s in states.items())
    known = all(s.get('mode') and s.get('site') for s in states.values())
    if not known or len(prim)!=1:
        add(layer,'Replication roles','CRITICAL' if known or len(prim)==2 else 'UNKNOWN',summary)
        add(layer,'System replication','UNKNOWN','Cannot verify the two-site pair')
    else:
        p = prim[0]
        q = next(h for h in db if h!=p)
        a,b = states[p],states[q]
        valid = (b['mode']==cfg['replication'] and a['site']!=b['site'] and
                 (not b.get('source') or b['source']==a['site']))
        add(layer,'Replication roles','OK' if valid else 'CRITICAL',summary+
            ' · expected '+cfg['replication']+' on peer')
        agree = (owned(dr,'hana','Promoted')==p and owned(dr,'hana','Unpromoted')==q)
        add(layer,'Pacemaker promotion',('OK' if agree else 'CRITICAL') if dr else 'UNKNOWN',
            'Expected '+p+' promoted and '+q+' unpromoted')
        sites = a.get('sites',{})
        peer = sites.get(b['site'],{})
        rc = a.get('rc')
        if rc not in range(10,16):
            status = 'UNKNOWN'
        elif rc!=15:
            status = 'CRITICAL'
        elif not a.get('status') or not sites or not a.get('local'):
            status = 'UNKNOWN'
        else:
            ok = (a['status']=='ACTIVE' and a['local']==a['site'] and
                  set(sites)=={a['site'],b['site']} and
                  sites[a['site']].get('REPLICATION_MODE')=='PRIMARY' and
                  peer.get('SOURCE_SITE_ID')==a['site'] and
                  peer.get('REPLICATION_MODE')==cfg['replication'] and
                  peer.get('REPLICATION_STATUS')=='ACTIVE')
            status = 'OK' if ok else 'CRITICAL'
        add(layer,'System replication',status,
            'Site {} → {} · overall {} · peer {} · rc {}'.format(
            a['site'],b['site'],a.get('status') or 'unknown',
            peer.get('REPLICATION_STATUS','unknown'),rc))

    layer='Central services'
    cr = pacemaker(cs, layer)
    owners = {k:owned(cr,k,'Started') for k in ('ascs','ers')}
    split = set(owners.values())==set(cs)
    add(layer,'ASCS / ERS placement',('OK' if split else 'CRITICAL') if cr else 'UNKNOWN',
        'ASCS on {} · ERS on {}'.format(owners['ascs'] or '?',owners['ers'] or '?'))
    for k,needed in [('ascs',[('msg_server',),('enq_server','enserver')]),
                     ('ers',[('enq_replicator','enrepserver')])]:
        owner = owners[k]
        if owner in cs:
            add(layer,k.upper()+' on '+owner,*process_check(samples[owner].get(k),needed))
            for h in cs:
                if h==owner:
                    continue
                other=samples[h].get(k,{}).get('rows',{})
                if any('GREEN' in other.get(name,[]) for g in needed for name in g):
                    add(layer,k.upper()+' on '+h,'CRITICAL','Also running outside Pacemaker owner')
        else:
            add(layer,k.upper()+' processes','UNKNOWN','No unique active cluster owner')

    healthy, possible = set(), set()
    for h in apps:
        status, detail=process_check(samples[h].get('app'),[('disp+work',)])
        add('Application',nodes[h]['role'].upper()+' · '+h,status,detail)
        if status=='OK' and infrastructure[h]=='OK':
            healthy.add(zones[h])
        if 'CRITICAL' not in (status,infrastructure[h]):
            possible.add(zones.get(h,'unknown-'+h))
    status='OK' if len(healthy)>=2 else ('CRITICAL' if len(possible)<2 else 'UNKNOWN')
    add('Application','Healthy server coverage',status,
        str(len(healthy))+' confirmed healthy AZ(s) · target 2')
    return rows
