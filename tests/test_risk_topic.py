"""Qualitative risk reports must survive missing numerical recipes and preserve sources."""
import copy,json,os,sys,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
ROOT=tempfile.TemporaryDirectory(prefix='vasp-risk-')
os.environ['VASP_WEB_DATA_DIR']=ROOT.name
os.environ['VASP_AI_KEY_FILE']=str(Path(ROOT.name)/'ai.key')
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'backend'))

class RiskTopicTests(unittest.TestCase):
    def setUp(self):
        import config,storage,ai_chat_store,topic_simple,topic_reports
        config.ensure_data_dirs();self.storage=storage;self.simple=topic_simple;self.topics=topic_reports
        self.user={'user_id':'risk-user','username':'tester','role':'user'}
        self.project={'project_id':'p','name':'P','owner':'tester','server':'mock','expected_results':'NO3RR：M2 > M1 > M3',
                      'tasks':[{'task_id':'m2','model_name':'1_opt','dir_path':'P/free_energy/M2/1','status':'unconverged'}]}
        storage.save_db({'projects':[self.project]})
        self.conversation=ai_chat_store.create_conversation('risk-user','risk',None,None,'p')
        self.request={'property_id':'research.risk','model_queries':['M2'],'title':'预期偏离风险',
                      'assessment':{'background':'预期 M2 最好。','problem':'当前结果尚不支持预期。','impact':'仅限本步构型。',
                                    'explanation':'已观察：版本对应需核对。\n待验证：位点可能不合适。',
                                    'recommendation':'比较 Cu 顶位与桥位。\n比较吸附取向。\n统一参考口径。'}}
        self.guard=patch('ssh._get_client',side_effect=AssertionError('no HPC'));self.guard.start();self.addCleanup(self.guard.stop)

    def create(self,**kw):return self.simple.create(self.user,self.conversation,'只写风险讨论，不输出这段原始请求',self.request,**kw)

    def test_no_energy_required_three_sections_and_same_readback(self):
        from topic_content import readback
        with patch('properties.evaluate',side_effect=AssertionError('no numerical recipe')):
            doc=self.create()
        self.assertEqual(doc['stage'],'saved');self.assertEqual(doc['data']['science']['results'],[])
        h=self.topics.render_html(doc)
        self.assertEqual(h.count('<h2>'),3)
        for word in ('问题描述','可能根因','解决方案','预期 M2 最好','待验证：位点','比较 Cu 顶位'):
            self.assertIn(word,h);self.assertIn(word,readback(doc)['content']['text'])
        self.assertNotIn('这段原始请求',h);self.assertNotIn('P/free_energy',h)
        self.assertEqual(h.count('<ol>'),1);self.assertEqual(h.count('window.print'),0)
        self.assertIn('window.print',self.topics.render_html(doc,auto_print=True))

    def test_edit_preserves_frozen_evidence_and_revision(self):
        doc=self.create();frozen=copy.deepcopy(doc['data'])
        self.project['expected_results']='changed';self.storage.save_db({'projects':[self.project]})
        updated=self.simple.update_content(self.user,doc['topic_id'],{'expected_revision':1,'assessment':{'recommendation':'先做位点筛选。'}})
        self.assertEqual(updated['data'],frozen);self.assertEqual(updated['revision'],2)
        self.assertIn('先做位点筛选',self.topics.render_html(updated))
        with self.assertRaises(self.topics.RevisionConflict):
            self.simple.update_content(self.user,doc['topic_id'],{'expected_revision':1,'title':'stale'})
        with self.assertRaises(Exception):
            self.topics.load({'user_id':'other','username':'other','role':'user'},doc['topic_id'])

    def test_missing_sections_and_unverified_numeric_or_html_rejected(self):
        self.request['assessment']['recommendation']=''
        with self.assertRaisesRegex(ValueError,'讨论方案'):self.create()
        self.request['assessment']['recommendation']='生成方案'
        for text in ('差值为 0.5 eV','<img src=x onerror=alert(1)>'):
            self.request['assessment']['explanation']=text
            with self.assertRaisesRegex(ValueError,'Python'):self.create()

    def test_idempotency_and_project_authorization(self):
        doc=self.create(run_id='same-run');self.assertEqual(doc['topic_id'],self.create(run_id='same-run')['topic_id'])
        self.request['assessment']['problem']='new risk'
        with self.assertRaisesRegex(ValueError,'update_topic_report'):self.create(run_id='same-run')
        with self.assertRaises(Exception):
            self.simple.create({'user_id':'other','username':'other','role':'user'},self.conversation,'report',self.request)

    def test_excluded_neb_and_separate_barrier_disclaimer_do_not_trigger_path_review(self):
        from ai_chat_service import _required_path_reviews
        project={'tasks':[{'task_id':'path','task_type':'neb','model_name':'M2_H_mig_neb'}]}
        question='当前自由能问题生成风险报告，不要展示DOS、NEB、路径或进度。'
        answer='结构能差不能作为活化能垒。\n方案：先统一版本再重算自由能。'
        self.assertEqual(_required_path_reviews(question,answer,project),set())
        self.assertEqual(_required_path_reviews(question,'M2_H_mig_neb 建议直接续算。',project),{'path'})
        self.assertEqual(_required_path_reviews('现在NEB能垒能继续吗','需要核对。',project),{'path'})
        self.assertEqual(_required_path_reviews('不要盲目续算NEB，请评估目前路径是否合理。','需要核对。',project),{'path'})
        self.assertEqual(_required_path_reviews('梳理进度','NEB尚未收敛。建议直接续算。',project),{'path'})

if __name__=='__main__':unittest.main()
