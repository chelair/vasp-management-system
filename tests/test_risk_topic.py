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

class RiskComparisonTests(unittest.TestCase):
    def setUp(self):
        import config,storage,ai_chat_store,topic_simple,topic_reports
        from task_paths import task_files_dir
        config.ensure_data_dirs();self.storage=storage;self.simple=topic_simple;self.topics=topic_reports
        self.user={'user_id':'comparison-user','username':'compare','role':'user'}
        self.project={'project_id':'compare-p','name':'Comparison','owner':'compare','server':'mock',
                      'calc_description':'*NO3 → *NO2','expected_results':'B > A','tasks':[]}
        self.observations={}
        self.energies={'A1':-100.,'A2':-94.,'B1':-101.,'B2':-94.5}
        for model in ('A','B'):
            for state in (1,2):
                for kind in ('opt','frac'):
                    tid=model+str(state)+kind;group={'group_id':model,'group_type':'free_energy','group_role':'main_structure',
                                                   'name':model+'_NO3RR','structure_label':str(state)}
                    task={'task_id':tid,'model_name':str(state)+'_'+kind,'task_type':kind,'status':'completed','group':group,
                          'dir_path':'Comparison/free_energy/'+model+'_NO3RR/'+str(state)+('/frac' if kind=='frac' else ''),
                          'last_energy':self.energies[model+str(state)]}
                    if kind=='frac':task['correction']={( 'A',1):.3,('A',2):.1,('B',1):.4,('B',2):.2}[model,state]
                    self.project['tasks'].append(task)
                    self.observations[tid]=[{'observation_id':'obs-'+tid,'directory':{'known':True,'path':'/remote/'+model+'/'+str(state)},
                                            'data':{'last_energy':task['last_energy'],'force_converged':True}}]
                    folder=task_files_dir('Comparison',task);folder.mkdir(parents=True,exist_ok=True)
                    oxygens=4-state
                    text='test\n1\n10 0 0\n0 10 0\n0 0 10\nC N O\n1 1 '+str(oxygens)+'\nDirect\n'
                    coords=['0.1 0.1 0.1','0.4 0.4 0.5','0.3 0.4 0.5','0.4 0.5 0.5','0.5 0.4 0.5']
                    text+='\n'.join(coords[:2+oxygens])+'\n'
                    (folder/('CONTCAR' if kind=='opt' else 'POSCAR')).write_text(text)
        storage.save_db({'projects':[self.project]})
        self.conversation=ai_chat_store.create_conversation('comparison-user','compare',None,None,'compare-p')
        self.request={'property_id':'research.risk','model_queries':['A_NO3RR','B_NO3RR'],'assessment':{
            'background':'预期B更好。','problem':'当前结果存在偏离。','explanation':'需比较现有中间体。','recommendation':'比较位点。'}}
        self.patcher=patch('topic_risk.collect_task_observations',side_effect=lambda tid,limit:self.observations.get(tid,[]))
        self.patcher.start();self.addCleanup(self.patcher.stop)

    def create(self):return self.simple.create(self.user,self.conversation,'对比模型风险',self.request)

    def test_one_create_includes_structures_corrected_arithmetic_and_horizontal_alignment(self):
        import topic_tools
        doc=self.create();models=doc['data']['comparison']['models']
        self.assertEqual(len(doc['blocks']),4)
        self.assertAlmostEqual(models[0]['corrected_delta_ev'],5.8)
        self.assertAlmostEqual(models[1]['corrected_delta_ev'],6.3)
        self.assertAlmostEqual(models[1]['difference_from_first_ev'],.5)
        self.assertTrue(all(s['frequency_geometry_match'] for m in models for s in m['states']))
        h=self.topics.render_html(doc)
        self.assertEqual(h.count("data-report-widget='structure-3d'"),4)
        self.assertEqual(h.count('冻结结构的静态投影视图'),4)
        self.assertIn('A_NO3RR</th><th scope="col" class="col-emphasis">B_NO3RR',h)
        self.assertIn('+0.500',h);self.assertIn('不能当作反应自由能',h)
        result=topic_tools._model_report(doc)
        self.assertEqual([m['structures'] for m in result['comparison_coverage']['models']],[2,2])
        self.assertIn('+0.500',result['content']['text'])

    def test_text_edit_is_frozen_explicit_refresh_changes_same_report(self):
        doc=self.create();frozen=copy.deepcopy(doc['data'])
        self.observations['B2opt'][0]['data']['last_energy']=-93.5
        with patch('topic_risk.collect_task_observations',side_effect=AssertionError('ordinary edit cannot read sources')):
            edited=self.simple.update_content(self.user,doc['topic_id'],{'expected_revision':1,'assessment':{'problem':'修改文字。'}})
            self.assertEqual(edited['data'],frozen)
        fresh=self.simple.update_content(self.user,doc['topic_id'],{'expected_revision':2,'refresh_evidence':True})
        self.assertEqual(fresh['topic_id'],doc['topic_id']);self.assertEqual(fresh['revision'],3)
        self.assertAlmostEqual(fresh['data']['comparison']['models'][1]['difference_from_first_ev'],1.5)
        self.assertEqual(self.topics.load(self.user,doc['topic_id'],revision=1)['data'],frozen)

    def test_mismatched_frequency_structure_does_not_get_combined_or_hide_other_model(self):
        from task_paths import task_files_dir
        t=next(t for t in self.project['tasks'] if t['task_id']=='B2frac')
        p=task_files_dir('Comparison',t)/'POSCAR';p.write_text(p.read_text().replace('0.1 0.1 0.1','0.15 0.1 0.1'))
        doc=self.create();a,b=doc['data']['comparison']['models']
        self.assertIsNotNone(a['corrected_delta_ev']);self.assertIsNone(b['corrected_delta_ev'])
        self.assertIsNotNone(b['dft_delta_ev']);self.assertTrue(doc['simple']['warnings'])
        self.assertIn('频率结构不对应',self.topics.render_html(doc))

    def test_missing_structure_keeps_energy_and_does_not_fabricate_a_view(self):
        from task_paths import task_files_dir
        t=next(t for t in self.project['tasks'] if t['task_id']=='B2opt')
        (task_files_dir('Comparison',t)/'CONTCAR').unlink()
        doc=self.create();self.assertEqual(doc['data']['comparison']['models'][1]['states'][1]['dft_energy_ev'],-94.5)
        h=self.topics.render_html(doc);self.assertEqual(h.count("data-report-widget='structure-3d'"),3)
        self.assertIn('结构暂缺',h)

    def test_different_composition_change_is_not_compared_as_the_same_step(self):
        from task_paths import task_files_dir
        for kind,label in [('opt','CONTCAR'),('frac','POSCAR')]:
            t=next(t for t in self.project['tasks'] if t['task_id']=='B2'+kind)
            p=task_files_dir('Comparison',t)/label
            p.write_text(p.read_text().replace('1 1 2','1 1 1'))
        doc=self.create();model=doc['data']['comparison']['models'][1]
        self.assertIsNotNone(model['corrected_delta_ev']);self.assertIsNone(model['difference_from_first_ev'])
        self.assertIn('组成不同',self.topics.render_html(doc))

    def test_hidden_structure_is_hidden_in_both_3d_and_print_fallback(self):
        doc=self.create();deleted=doc['blocks'][0]['block_id']
        doc=self.simple.update_content(self.user,doc['topic_id'],{'expected_revision':1,'deleted_block_ids':[deleted]})
        h=self.topics.render_html(doc)
        self.assertEqual(h.count("data-report-widget='structure-3d'"),3)
        self.assertEqual(h.count('冻结结构的静态投影视图'),3)
        self.assertIn('-100.000000',h)

    def test_existing_quantities_bind_once_unknown_values_rejected_and_refresh_updates_text(self):
        doc=self.create()
        updated=self.simple.update_content(self.user,doc['topic_id'],{'expected_revision':1,'assessment':{
            'problem':'B相对A的差值约 0.5 eV。'}})
        self.assertIn('0.500 eV',updated['assessment_edits']['problem'])
        self.assertEqual(len(updated['assessment_bindings']),1)
        with self.assertRaisesRegex(ValueError,'Python'):
            self.simple.update_content(self.user,doc['topic_id'],{'expected_revision':2,'assessment':{'problem':'差值为 9.123 eV。'}})
        self.observations['B2opt'][0]['data']['last_energy']=-93.5
        fresh=self.simple.update_content(self.user,doc['topic_id'],{'expected_revision':2,'refresh_evidence':True})
        self.assertIn('1.500 eV',fresh['assessment_edits']['problem'])
        self.assertNotIn('0.500 eV',fresh['assessment_edits']['problem'])

    def test_risk_binding_and_compound_name_search_avoid_rediscovery(self):
        import topic_tools
        doc=self.create();result=topic_tools._model_report(doc)
        self.assertEqual(result['risk_evidence_binding']['model_queries'],['A_NO3RR','B_NO3RR'])
        self.assertFalse(result['risk_evidence_binding']['needs_initial_refresh'])
        found=topic_tools.dispatch(self.user,self.conversation,'','search_report_data',{'query':'NO3RR 台阶 *NO3 *NO2 中间体'})
        self.assertEqual(found['total'],8)
        self.simple.update_content(self.user,doc['topic_id'],{'expected_revision':1,'title':'B 的 NO3RR 结果偏离预期：风险讨论'})
        found=topic_tools.dispatch(self.user,self.conversation,'','list_topic_reports',{'query':'B NO3RR 结果偏离预期'})
        self.assertEqual(found['total'],1)

if __name__=='__main__':unittest.main()
