import contextlib
import io
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

import checks
import probe
import runner
from simulate import sample, crm_xml, green


class Suite(unittest.TestCase):
    def setUp(self):
        self.c=json.loads((runner.HERE/'landscape.example.json').read_text())
        self.ec,self.obs=sample(self.c)

    def verify(self, level, label=None):
        rows=checks.evaluate(self.c,self.ec,self.obs)
        self.assertEqual(checks.worst(rows),level,rows)
        if label:
            self.assertTrue(any(r['check']==label and r['status']==level for r in rows),rows)

    def test_baseline(self):
        self.verify('OK')

    def test_reversed_roles(self):
        self.ec,self.obs=sample(self.c,'failover')
        self.verify('OK')

    def test_one_az(self):
        self.ec[self.c['nodes'][1]['id']]['AvailabilityZone']='us-east-1a'
        self.verify('CRITICAL','HANA placement')

    def test_impaired_disk(self):
        list(self.ec.values())[4]['AttachedEbsStatus']['Status']='impaired'
        self.verify('CRITICAL','Healthy server coverage')

    def test_stopped_app(self):
        list(self.ec.values())[4]['InstanceState']['Name']='stopped'
        self.verify('CRITICAL','Healthy server coverage')

    def test_missing_instance(self):
        self.ec.pop(self.c['nodes'][4]['id'])
        self.verify('UNKNOWN','Healthy server coverage')

    def test_bad_agent(self):
        del self.obs['db01']
        self.verify('UNKNOWN','System replication')

    def test_wrong_host(self):
        self.obs['app01']['host']='other'
        self.verify('UNKNOWN','Healthy server coverage')

    def test_dual_primary(self):
        self.obs['db02']['hsr']['mode']='PRIMARY'
        self.verify('CRITICAL','Replication roles')

    def test_no_primary(self):
        self.obs['db01']['hsr']['mode']='SYNC'
        self.verify('CRITICAL','Replication roles')

    def test_mode_drift(self):
        self.obs['db02']['hsr']['mode']='ASYNC'
        self.verify('CRITICAL','Replication roles')

    def test_wrong_peer(self):
        self.obs['db01']['hsr']['sites']['2']['SOURCE_SITE_ID']='3'
        self.verify('CRITICAL','System replication')

    def test_hsr_codes(self):
        for rc in range(10,15):
            self.obs['db01']['hsr']['rc']=rc
            self.verify('CRITICAL','System replication')
        self.obs['db01']['hsr']['rc']=127
        self.verify('UNKNOWN','System replication')

    def test_missing_hsr_details(self):
        del self.obs['db01']['hsr']['sites']
        self.verify('UNKNOWN','System replication')

    def test_quorum_and_fencing(self):
        for flag in ['quorum','fencing','maintenance','stop']:
            self.ec,self.obs=sample(self.c)
            self.obs['cs01']['crm'][flag]='true' if flag in ['maintenance','stop'] else 'false'
            self.verify('CRITICAL','cs01 cluster')

    def test_failed_action(self):
        self.obs['db02']['crm']['failures']=1
        self.verify('CRITICAL','db02 cluster')

    def test_fence_absent(self):
        self.obs['cs02']['crm']['resources'].pop()
        self.verify('CRITICAL','cs02 cluster')

    def test_mismatched_owner(self):
        self.obs['db01']['crm']=probe.cluster(crm_xml(self.c,True,True))
        self.verify('CRITICAL','Pacemaker promotion')
        self.verify('CRITICAL','Cluster agreement')

    def test_colocated(self):
        self.obs['cs01']['crm']['resources'][1]['nodes']=['cs01']
        self.verify('CRITICAL','ASCS / ERS placement')

    def test_duplicate_active_service(self):
        self.obs['cs01']['ers']=green('enq_replicator')
        self.verify('CRITICAL','ERS on cs01')

    def test_required_process(self):
        self.obs['cs01']['ascs']=green('msg_server')
        self.verify('CRITICAL','ASCS on cs01')

    def test_mixed_process(self):
        self.obs['app01']['app']['rows']['disp+work']=['GREEN','GRAY']
        self.verify('CRITICAL','Healthy server coverage')

    def test_nonowner_inactive(self):
        self.obs['cs02']['ascs']={'rc':4,'rows':{'msg_server':['GRAY']}}
        self.verify('OK')

    def test_degraded(self):
        self.ec,self.obs=sample(self.c,'degraded')
        self.verify('CRITICAL','System replication')
        self.verify('CRITICAL','ERS on cs02')
        self.verify('CRITICAL','Healthy server coverage')

    def test_legacy(self):
        self.obs['cs01']['ascs']=green('msg_server','enserver')
        self.obs['cs02']['ers']=green('enrepserver')
        self.verify('OK')

    def test_invalid_identifiers(self):
        for key,val in [('sid','S4Q;id'),('ascs_nr','a1'),('document','AWS-RunShellScript')]:
            with self.assertRaises(ValueError):
                runner.document(dict(self.c,**{key:val}))

    def test_duplicate_inventory(self):
        self.c['nodes'][3]['host']='db01'
        with self.assertRaises(ValueError):
            runner.validate(self.c)

    def test_doc_shell(self):
        d=runner.document(self.c)
        self.assertNotIn('parameters',d)
        cmd=d['mainSteps'][0]['inputs']['runCommand'][0]
        subprocess.run(['/bin/sh','-n'],input=cmd.encode(),check=True)
        compile(cmd.split("'PY_HA'\n")[1].split("\nPY_HA")[0],'inline','exec')
        self.assertEqual(len(runner.policy(self.c)['Statement'][0]['Resource']),7)

    def test_simulated_raw_outputs(self):
        def run(args,sid=None):
            if args[0]=='crm_mon':
                return 0,crm_xml(self.c)
            if args[0].endswith('hdbnsutil'):
                return 0,'mode=primary\nsite id=1\n'
            if args[0].endswith('HDBSettings.sh'):
                return 15,('overall_replication_status=ACTIVE\nlocal_site_id=1\n'
                           'site/1/REPLICATION_MODE=PRIMARY\nsite/2/REPLICATION_MODE=SYNC\n'
                           'site/2/SOURCE_SITE_ID=1\nsite/2/REPLICATION_STATUS=ACTIVE\n')
            return 3,('GetProcessList\nOK\nname, description, dispstatus, textstatus\n'
                      'hdbnameserver, Name Server, GREEN, Running\n'
                      'hdbindexserver, Index Server, GREEN, Running\n')
        out=io.StringIO()
        with patch.object(probe,'run',side_effect=run),patch.object(probe.socket,'gethostname',return_value='db01.local'),contextlib.redirect_stdout(out):
            probe.collect(dict(self.c,revision='demo'))
        self.obs['db01']=json.loads(out.getvalue())
        self.verify('OK')

    def test_refuse_demo_live(self):
        with patch.object(runner,'aws') as call, self.assertRaises(ValueError):
            runner.live(self.c)
        call.assert_not_called()

    def realistic_ids(self):
        self.c['account']='123456789012'
        for n in self.c['nodes']:
            n['id']=n['id'].replace('i-0','i-a')
        self.ec,self.obs=sample(self.c)

    def test_wrong_account(self):
        self.realistic_ids()
        with patch.object(runner,'aws',return_value={'Account':'999999999999'}) as call:
            with self.assertRaises(ValueError):
                runner.live(self.c)
            self.assertEqual(call.call_count,1)

    def test_ssm_denied_with_ec2_failure(self):
        self.realistic_ids()
        list(self.ec.values())[0]['InstanceStatus']['Status']='impaired'
        responses=[{'Account':self.c['account']}, {'InstanceStatuses':list(self.ec.values())},
                   RuntimeError('AccessDenied')]
        with patch.object(runner,'aws',side_effect=responses):
            rows=runner.live(self.c)
        self.assertEqual(checks.worst(rows),'CRITICAL')
        self.assertTrue(any('AccessDenied' in r['detail'] for r in rows))

    def test_full_mock_aws(self):
        self.realistic_ids()
        rev=runner.fingerprint(self.c)
        def mock(c,svc,op,*args):
            if op=='get-caller-identity':
                return {'Account':self.c['account']}
            if op=='describe-instance-status':
                return {'InstanceStatuses':list(self.ec.values())}
            if op=='send-command':
                self.assertEqual(args[1],self.c['document'])
                return {'Command':{'CommandId':'abc'}}
            self.assertEqual(op,'get-command-invocation')
            n=next(n for n in c['nodes'] if n['id']==args[-1])
            payload=dict(self.obs[n['host']],revision=rev)
            return {'CommandId':'abc','InstanceId':args[-1],'ResponseCode':0,'Status':'Success',
                    'StandardOutputContent':json.dumps(payload)}
        with patch.object(runner,'aws',side_effect=mock),patch.object(runner.time,'sleep'):
            self.assertEqual(checks.worst(runner.live(self.c)),'OK')
            rev='stale'
            self.assertEqual(checks.worst(runner.live(self.c)),'UNKNOWN')


if __name__=='__main__':
    unittest.main()
