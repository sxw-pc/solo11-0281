import json,tempfile,unittest
from pathlib import Path
import cloudcourt
from cloudcourt.store import connect,one,replay

ROOT=Path(__file__).resolve().parents[1]
class NatTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.path=Path(self.tmp.name)/'state.sqlite';self.db=connect(str(self.path))
    def tearDown(self):self.db.close();self.tmp.cleanup()
    def act(self,sub,x):return cloudcourt.MODULES[sub].run(self.db,x)
    def fixture(self,name):
        events=json.loads((ROOT/'fixtures'/f'{name}.json').read_text(encoding='utf-8'))
        return [self.act(e['subsystem'],e['payload']) if 'subsystem' in e else self.act(name.split('-')[0],e) for e in events]
    def start(self):
        self.fixture('pool-normal');self.fixture('session-normal');self.fixture('handoff-normal')
    def test_module_inside_this_repo(self):self.assertEqual(Path(cloudcourt.__file__).resolve().parents[1],ROOT)
    def test_pool_guarantee_and_overlap(self):
        self.assertEqual(self.fixture('pool-normal')[-1]['decision'],'block_reserved')
        self.assertEqual(self.act('pool',{'event_id':'overlap','op':'block','id':'overlap','ip':'203.0.113.10','tenant':'tenant-a','generation':1,'first':40001,'last':40002,'at':3,'expires':200})['decision'],'block_denied')
        self.assertEqual(self.act('pool',{'event_id':'over-quota','op':'block','id':'over-quota','ip':'203.0.113.10','tenant':'tenant-a','generation':1,'first':40002,'last':40002,'at':3,'expires':200})['decision'],'block_denied')
    def test_mapping_uniqueness_and_tenant_scope(self):
        self.fixture('pool-normal');self.fixture('session-normal')
        x=dict(event_id='duplicate-port',op='open',id='mapping-x',block='block-a',tenant='tenant-a',inside_ip='10.0.0.8',inside_port=5010,outside_ip='203.0.113.10',outside_port=40000,dest_ip='198.51.100.10',dest_port=443,protocol='tcp',at=12,expires=100)
        self.assertEqual(self.act('session',x)['decision'],'mapping_denied')
        self.assertEqual(one(self.db,"SELECT existing_mapping,status FROM mapping_conflicts WHERE id='mapping-x'")['status'],'isolated')
        self.assertEqual(self.act('session',dict(x,event_id='wrong-tenant',tenant='tenant-b',outside_port=40001))['decision'],'mapping_denied')
    def test_fence_and_target_receipt_are_separate(self):
        self.fixture('pool-normal');self.fixture('session-normal')
        self.assertEqual(self.act('handoff',{'event_id':'h1','op':'plan','id':'plan-a','ip':'203.0.113.10','old_gateway':'edge-a','new_gateway':'edge-b','generation':1,'at':20})['decision'],'handoff_planned')
        self.assertEqual(self.act('handoff',{'event_id':'too-early','op':'promote','plan':'plan-a','at':21})['decision'],'promote_denied')
        self.assertEqual(self.act('handoff',{'event_id':'ready','op':'receipt','id':'ready','plan':'plan-a','kind':'target_ready','gateway':'edge-b','at':22})['decision'],'target_ready')
        self.assertEqual(self.act('handoff',{'event_id':'still-no-fence','op':'promote','plan':'plan-a','at':23})['decision'],'promote_denied')
    def test_pool_gateway_cannot_bypass_handoff_after_old_port_release(self):
        self.fixture('pool-normal');self.fixture('session-normal')
        self.act('handoff',{'event_id':'h1','op':'plan','id':'plan-a','ip':'203.0.113.10','old_gateway':'edge-a','new_gateway':'edge-b','generation':1,'at':20})
        self.act('handoff',{'event_id':'h2','op':'fence','id':'fence-a','plan':'plan-a','gateway':'edge-a','receipt':'edge-a-fence-20','at':21})
        self.act('session',{'event_id':'fin','op':'state','id':'fin','mapping':'mapping-a','generation':1,'kind':'FIN','sequence':1,'at':22})
        self.act('session',{'event_id':'finish','op':'finish','mapping':'mapping-a','at':27,'wait':5})
        self.assertEqual(self.act('pool',{'event_id':'release','op':'release','block':'block-a'})['decision'],'block_released')
        self.assertEqual(self.act('pool',{'event_id':'bypass','op':'gateway','ip':'203.0.113.10','gateway':'edge-b','generation':2})['decision'],'gateway_requires_handoff')
        self.assertEqual(one(self.db,"SELECT generation FROM egress_ips WHERE ip='203.0.113.10'")['generation'],1)
    def test_old_session_blocks_same_port_on_new_gateway(self):
        self.start()
        self.assertEqual(self.act('pool',{'event_id':'release-early','op':'release','block':'block-a'})['decision'],'release_denied')
        self.assertEqual(self.act('pool',{'event_id':'new-block-early','op':'block','id':'block-b','ip':'203.0.113.10','tenant':'tenant-a','generation':2,'first':40000,'last':40001,'at':24,'expires':300})['decision'],'block_denied')
        self.assertEqual(self.act('handoff',{'event_id':'complete-early','op':'complete','plan':'plan-a'})['decision'],'drain_incomplete')
    def test_drain_then_same_port_reuse_and_old_fin_isolated(self):
        self.start();result=self.fixture('path')
        self.assertEqual([r['decision'] for r in result],['mapping_draining','mapping_closed','block_released','block_reserved','mapping_active','drain_complete'])
        self.assertEqual(self.act('session',{'event_id':'late-fin','op':'state','id':'late-fin','mapping':'mapping-a','generation':1,'kind':'FIN','sequence':2,'at':50})['decision'],'state_denied')
        self.assertEqual(one(self.db,"SELECT status FROM nat_mappings WHERE id='mapping-b'")['status'],'active')
    def test_wait_cannot_be_shortened_by_caller(self):
        self.start();self.act('session',{'event_id':'fin','op':'state','id':'fin','mapping':'mapping-a','generation':1,'kind':'FIN','sequence':1,'at':30})
        self.assertEqual(self.act('session',{'event_id':'fast-finish','op':'finish','mapping':'mapping-a','at':31,'wait':0})['decision'],'finish_denied')
    def test_renew_cannot_keep_old_gateway_session_forever(self):
        self.start()
        self.assertEqual(self.act('session',{'event_id':'old-renew','op':'renew','mapping':'mapping-a','at':24,'max_idle':100,'expires':300})['decision'],'renew_denied')
    def test_spare_loan_does_not_take_guaranteed_block(self):
        self.fixture('pool-normal')
        self.assertEqual(self.act('pool',{'event_id':'bad-loan','op':'loan','block':'block-a','borrower':'tenant-b','at':3,'expires':50})['decision'],'loan_denied')
        self.assertEqual(self.act('pool',{'event_id':'spare','op':'spare','id':'spare-a','ip':'203.0.113.10','generation':1,'first':41000,'last':41000,'at':3,'expires':200})['decision'],'spare_reserved')
        self.assertEqual(self.act('pool',{'event_id':'loan','op':'loan','block':'spare-a','borrower':'tenant-b','at':4,'expires':50})['decision'],'block_loaned')
        self.assertEqual(self.act('pool',{'event_id':'return','op':'return_loan','block':'spare-a'})['decision'],'loan_returned')
    def test_event_replay_and_six_fixtures(self):
        self.start();self.fixture('path')
        for name in ('pool-failure','session-failure','handoff-failure'):self.fixture(name)
        first=json.loads((ROOT/'fixtures'/'pool-normal.json').read_text(encoding='utf-8'))[0]
        self.assertEqual(self.act('pool',first)['decision'],'gateway_active')
        self.assertEqual(self.act('pool',dict(first,gateway='forged'))['decision'],'event_identity_conflict')
        check=replay(str(self.path));self.assertTrue(check['verified'],check['mismatch']);self.assertEqual(check['decisions'],22)

print('module_file',cloudcourt.__file__)
