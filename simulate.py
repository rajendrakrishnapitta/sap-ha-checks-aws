"""Synthetic data only, passed through the same parsers used by the SSM probe."""
from copy import deepcopy

from probe import cluster


def crm_xml(c,db=True,swap=False):
    first,second=('db01','db02') if db else ('cs01','cs02')
    if swap:
        first,second=second,first
    def resource(key,owner,role='Started'):
        agent='stonith:fence_aws' if key=='fence' else 'ocf::heartbeat:SAPInstance'
        rid=c['resources'].get(key,key)
        return (f'<resource id="{rid}" role="{role}" active="true" managed="true" '
                f'resource_agent="{agent}" failed="false"><node name="{owner}"/></resource>')
    if db:
        items='<clone>'+resource('hana',first,'Promoted')+resource('hana',second,'Unpromoted')+'</clone>'
    else:
        items='<group>'+resource('ascs',first)+'</group><group>'+resource('ers',second)+'</group>'
    return f'''<pacemaker-result api-version="2.20"><summary>
    <current_dc name="{first}" present="true" with_quorum="true"/>
    <cluster_options stonith-enabled="true" maintenance-mode="false" stop-all-resources="false"/>
    </summary><nodes><node name="{first}" online="true"/><node name="{second}" online="true"/></nodes>
    <resources>{items}{resource('fence',first)}</resources><failures/></pacemaker-result>'''


def green(*names):
    return {'rc':3,'rows':{name:['GREEN'] for name in names}}


def sample(c,scenario='healthy'):
    swap=scenario=='failover'
    ec2,obs={},{}
    for i,n in enumerate(c['nodes']):
        ec2[n['id']]={'InstanceId':n['id'],'InstanceState':{'Name':'running'},
                      'AvailabilityZone':c['region']+('a' if i%2==0 else 'b'),
                      'InstanceStatus':{'Status':'ok'},'SystemStatus':{'Status':'ok'},
                      'AttachedEbsStatus':{'Status':'ok'}}
        h=n['host']
        data=obs[h]=dict(n,sid=c['sid'])
        main=(i%2==0)!=swap
        if n['role'] in ('hana','central'):
            data['crm']=cluster(crm_xml(c,n['role']=='hana',swap))
        if n['role']=='hana':
            data['db']=green('hdbnameserver','hdbindexserver')
            a,b=('2','1') if swap else ('1','2')
            if main:
                data['hsr']={'mode':'PRIMARY','site':a,'status':'ACTIVE','local':a,'rc':15,
                             'sites':{a:{'REPLICATION_MODE':'PRIMARY'},
                                      b:{'REPLICATION_MODE':'SYNC','SOURCE_SITE_ID':a,
                                         'REPLICATION_STATUS':'ACTIVE'}}}
            else:
                data['hsr']={'mode':'SYNC','site':b,'source':a}
        elif n['role']=='central':
            data['ascs']=green('msg_server','enq_server') if main else {'rc':1,'rows':{}}
            data['ers']=green('enq_replicator') if not main else {'rc':1,'rows':{}}
        else:
            data['app']=green('disp+work','gwrd','icman')
    if scenario=='degraded':
        a=obs['db01']['hsr']
        a.update(rc=14,status='SYNCING')
        a['sites']['2']['REPLICATION_STATUS']='SYNCING'
        obs['app02']['app']['rows']['disp+work']=['GRAY']
        obs['cs02']['ers']['rows']['enq_replicator']=['RED']
    if scenario=='unknown':
        del obs['db02']
        del obs['app02']
    return ec2,deepcopy(obs)
