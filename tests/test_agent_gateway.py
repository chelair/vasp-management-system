"""阶段1离线集成：临时项目库/真实HTTP鉴权/Mock SSH和LSF。独立进程运行。"""
import copy
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / 'backend'), str(Path(__file__).resolve().parent)]
from mock_hpc import MockHpc


class GatewayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix='vasp-gateway-')
        cls.root = Path(cls.temp.name)
        os.environ['VASP_WEB_DATA_DIR'] = str(cls.root / 'data')
        os.environ['VASP_SSH_MOCK'] = '1'
        os.environ['VASP_MOCK_REMOTE_ROOT'] = str(cls.root / 'remote')
        os.environ.pop('VASP_SYNC_REMOTE_DIRS', None)
        import config
        if config.DATA_DIR.resolve() != (cls.root / 'data').resolve():
            raise unittest.SkipTest('需独立进程运行test_agent_gateway.py')
        import auth, storage, paths, permissions
        from automation import gateway, ledger, store, budget, unknown, scheduler
        from routers import jobs
        cls.auth, cls.storage, cls.paths, cls.permissions = auth, storage, paths, permissions
        cls.gateway, cls.ledger, cls.store, cls.budget, cls.unknown, cls.scheduler = gateway, ledger, store, budget, unknown, scheduler
        cls.jobs = jobs
        config.ensure_data_dirs()
        cls.hpc = MockHpc(cls.root / 'remote', paths.remote_root('server1'))
        cls.owner, _ = auth.create_user('owner', 'MockPassword123!', role='user')
        cls.admin, _ = auth.create_user('admin', 'MockPassword123!', role='admin')
        cls.agent, _ = auth.create_user('agent', 'MockPassword123!', role='agent', delegate_to='owner')
        cls.other, _ = auth.create_user('other', 'MockPassword123!', role='user')

    @classmethod
    def tearDownClass(cls):
        cls.scheduler.stop()
        cls.temp.cleanup()

    def setUp(self):
        self.hpc.reset()
        from automation import audit
        audit.AUDIT_FILE.unlink(missing_ok=True)
        os.environ.pop('MOCK_BJOBS_ERROR', None)
        self.remote = self.hpc.write_inputs('STAGE1/T1', {'vasp.lsf': '#!/bin/bash\n#BSUB -n 24\n#BSUB -W 01:00\n#BSUB -q normal\nmpirun vasp_std\n'})
        self.db = {'projects': [{'name': 'STAGE1', 'server': 'server1', 'owner': 'owner', 'tasks': [
            {'task_id': 't1', 'task_type': 'opt', 'status': 'pending', 'model_name': 'T1',
             'remote_dir': 'STAGE1/T1', 'dir_path': 'STAGE1/T1', 'input_state': {}}]}]}
        self.storage.save_db(self.db, backup=False)
        for file in (self.ledger.FILE, self.store.HISTORY_FILE, self.store.RUNS_FILE, self.store.AUTOMATION_FILE):
            file.unlink(missing_ok=True)
        self.store.save_settings({'enabled': True, 'dry_run': False, 'schedules_enabled': False})
        self.token, self.session = self.auth.create_session(self.agent, scope=['write'])
        self.grant = self.gateway.create_grant(self.owner, {
            'agent_username': 'agent', 'task_ids': ['t1'], 'allowed_actions': ['task.submit', 'task.continuation'],
            'queue': 'normal', 'limits': {'max_core_hours': 100, 'max_walltime_hours': 2, 'max_cores': 24},
        })
        with self.ledger.transaction() as doc:
            doc['enabled'] = True
        self.gateway.change_grant(self.owner, self.grant['id'], enabled=True)
        self.sync_patch = patch.object(self.jobs, '_schedule_input_sync')
        self.sync_patch.start()
        self.addCleanup(self.sync_patch.stop)

    def execute(self, **changes):
        args = dict(user=self.agent, session=self.session, grant_id=self.grant['id'], action='task.submit',
                    task_id='t1', idempotency_key='once')
        args.update(changes)
        return self.gateway.execute(**args)

    def test_manual_and_controlled_submissions_keep_script_job_name(self):
        from dashboard import build_running_tasks
        script = (self.remote/'vasp.lsf').read_text().replace('#BSUB -n 24', '#BSUB -J "PATH1_neb"\n#BSUB -n 24')
        (self.remote/'vasp.lsf').write_text(script)
        controlled = self.execute()
        self.assertEqual(self.unknown.jobs('server1')[0]['name'], 'PATH1_neb')
        self.assertNotIn(' -J ', self.hpc.calls()[0])
        self.assertEqual((self.hpc.root/'_mock_bsub_stdin').read_text(), script)
        self.hpc.set_jobs([[controlled['job_id'], 'EXIT', controlled['plan']['work_dir'], 'PATH1_neb']])
        self.gateway.reconcile(controlled['id'])
        os.environ['MOCK_BSUB_JOB_ID'] = '230002'
        self.addCleanup(lambda: os.environ.pop('MOCK_BSUB_JOB_ID', None))
        project, task = self.gateway.actions.load_task('t1')
        result = self.gateway.safe_submit(project, task)
        self.assertEqual(result['job_id'], '230002')
        self.assertNotIn(' -J ', self.hpc.calls()[1])
        rows = self.unknown.jobs('server1')
        self.assertTrue(all(row['name'] == 'PATH1_neb' for row in rows))
        dashboard = build_running_tasks(self.storage.load_db(), {'jobs': [
            {'job_id': '230002', 'name': 'PATH1_neb', 'status': 'RUN', 'cores': 24}]})
        self.assertEqual(dashboard[0]['task_id'], 't1')
        self.assertEqual(dashboard[0]['project_name'], 'STAGE1')

    def test_recover_lost_receipt_from_directory_ignores_same_name_elsewhere(self):
        self.hpc.install_bsub('lost')
        with self.assertRaises(self.jobs.ActionError):
            self.execute()
        record = next(iter(self.ledger.read()['actions'].values()))
        rows = self.unknown.jobs('server1')
        rows += [dict(rows[0], job_id='999', directory=rows[0]['directory']+'/other'),
                 dict(rows[0], job_id='888', state='EXIT')]
        self.hpc.set_jobs([[r[k] for k in ('job_id','state','directory','name')] for r in rows])
        recovered = self.gateway.reconcile(record['id'])[0]
        self.assertEqual(recovered['job_id'], '230001')
        self.assertEqual(recovered['scheduler_state'], 'RUN')
        self.assertEqual(self.hpc.submit_count(), 1)

    def test_pending_jobs_use_submission_directory_until_execution_starts(self):
        from lsf_state import parse_jobs
        output = '123|PEND|-|/project/neb/con2|PATH1_neb\n124|RUN|/project/con3|/project|other\n'
        rows = parse_jobs(output)
        record = {'job_id': '123', 'plan': {'work_dir': '/project/neb/con2'}}
        self.assertEqual(self.unknown.find(record, rows)['state'], 'PEND')
        self.assertEqual(self.unknown.find(dict(record, job_id=None), rows)['job_id'], '123')
        self.assertEqual(rows[1]['directory'], '/project/con3')

    def test_job_identity_requires_exact_directory_and_unique_recovery(self):
        directory = '/project/neb/con2'
        record = {'job_id': '123', 'plan': {'work_dir': directory}, 'execution_name': 'legacy_vm_id'}
        row = {'job_id': '123', 'state': 'RUN', 'directory': directory, 'name': '脚本名称'}
        self.assertEqual(self.unknown.find(record, [row]), row)
        self.assertIsNone(self.unknown.find(record, [dict(row, directory=directory+'/other')]))
        self.assertIsNone(self.unknown.find(record, [dict(row, job_id='456')]))
        lost = dict(record, job_id=None)
        self.assertEqual(self.unknown.find(lost, [row]), row)
        self.assertIsNone(self.unknown.find(lost, [row, dict(row, job_id='456')]))
        self.assertIsNone(self.unknown.find(lost, [dict(row, state='EXIT'), dict(row, job_id='456', state='DONE')]))

    def test_normal_and_ten_identical_requests(self):
        first = self.execute()
        self.assertEqual(first['status'], 'succeeded')
        for _ in range(10):
            self.assertEqual(self.execute()['id'], first['id'])
        self.assertEqual(self.hpc.submit_count(), 1)
        self.assertEqual(self.ledger.get(first['id'])['reservation'], 24)

    def test_two_concurrent_workers_submit_once(self):
        def run():
            try:
                return self.execute()
            except self.scheduler._TaskBusy:
                return {'status': 'busy'}
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: run(), range(2)))
        self.assertGreaterEqual(sum(r['status'] == 'succeeded' for r in results), 1)
        self.assertEqual(self.hpc.submit_count(), 1)

    def test_lost_bsub_response_reconcile_never_resubmits(self):
        self.hpc.install_bsub('lost')
        with self.assertRaises(self.jobs.ActionError):
            self.execute()
        record = list(self.ledger.read()['actions'].values())[0]
        self.assertEqual(record['status'], 'unknown')
        self.assertEqual(self.hpc.submit_count(), 1)
        self.assertEqual(self.execute()['id'], record['id'])
        self.assertEqual(self.ledger.read()['actions'][record['id']]['reservation'], 24)
        recovered = self.gateway.reconcile(record['id'])[0]
        self.assertEqual(recovered['job_id'], '230001')
        self.assertEqual(recovered['scheduler_state'], 'RUN')
        self.assertEqual(self.hpc.submit_count(), 1)

    def test_lost_submission_is_released_when_lsf_has_no_job(self):
        self.hpc.install_bsub('lost')
        with self.assertRaises(self.jobs.ActionError): self.execute()
        self.hpc.set_jobs([])
        released = self.gateway.reconcile()[0]
        self.assertTrue(released.get('released'))
        self.assertEqual(released['reservation'], 0)
        # 目录里没有活跃作业：允许重新提交（同目录并发仍由实时 bjobs 拦）。
        self.hpc.install_bsub()
        self.execute(idempotency_key='another')
        self.assertEqual(self.hpc.submit_count(), 2)

    def test_budget_limits_missing_and_invalid_resources(self):
        for field, value in [('max_core_hours', 23), ('max_cores', 23), ('max_walltime_hours', .5)]:
            with self.subTest(field=field):
                with self.ledger.transaction() as doc:
                    doc['grants'][self.grant['id']]['limits'][field] = value
                with self.assertRaises(ValueError): self.execute()
                with self.ledger.transaction() as doc:
                    doc['grants'][self.grant['id']]['limits'] = self.grant['limits']
        self.assertEqual(self.hpc.submit_count(), 0)
        for script in ('#BSUB -n 24\n', '#BSUB -n 24\n#BSUB -W 01:00\n#BSUB -q normal\n#BSUB -J jobs[1-9]\n'):
            (self.remote/'vasp.lsf').write_text(script)
            with self.assertRaises(ValueError): self.execute()
        self.assertEqual(self.hpc.submit_count(), 0)

    def test_dry_run_no_ledger_or_remote_changes(self):
        before = self.ledger.FILE.read_bytes()
        result = self.execute(dry_run=True)
        self.assertEqual(result['status'], 'dry_run')
        self.assertEqual(self.ledger.FILE.read_bytes(), before)
        self.assertEqual(self.hpc.submit_count(), 0)
        self.store.save_settings({'dry_run': True})
        self.assertEqual(self.execute(dry_run=False)['status'], 'dry_run')
        self.assertEqual(self.hpc.submit_count(), 0)

    def test_pause_revocation_and_cross_project_denied(self):
        self.gateway.change_grant(self.owner, self.grant['id'], enabled=False)
        with self.assertRaises(ValueError): self.execute()
        self.gateway.change_grant(self.owner, self.grant['id'], enabled=True)
        self.auth.delete_session(self.auth.session_key(self.session))
        with self.assertRaises(self.permissions.PermissionDenied): self.execute()
        with self.assertRaises(self.permissions.PermissionDenied): self.execute(user=self.other, session=None)
        self.assertEqual(self.hpc.submit_count(), 0)

    def test_audit_and_storage_failure_before_execution(self):
        from automation import audit
        with patch.object(audit, 'write', side_effect=OSError('audit disk full')):
            with self.assertRaises(OSError): self.execute()
        self.assertEqual(self.hpc.submit_count(), 0)
        self.ledger.FILE.unlink()
        with self.ledger.transaction() as doc:
            doc['enabled'] = True
            doc['grants'][self.grant['id']] = {**self.grant, 'enabled': True}
        with patch.object(self.ledger, 'write', side_effect=OSError('ledger disk full')):
            with self.assertRaises(OSError): self.execute()
        self.assertEqual(self.hpc.submit_count(), 0)

    def test_corrupt_ledger_fails_closed(self):
        self.ledger.FILE.write_text('{broken')
        with self.assertRaises(ValueError): self.execute()
        self.assertEqual(self.hpc.submit_count(), 0)

    def test_changed_idempotent_payload_rejected(self):
        self.execute()
        with self.assertRaises(ValueError): self.execute(action='task.continuation')
        self.assertEqual(self.hpc.submit_count(), 1)

    def test_foreign_active_lsf_job_blocks_pending_task(self):
        self.hpc.set_jobs([['999', 'RUN', self.paths.remote_root('server1')+'/STAGE1/T1', 'other']])
        with self.assertRaises(ValueError): self.execute()
        self.assertEqual(self.hpc.submit_count(), 0)

    def test_finished_reservation_consumed_conservatively(self):
        record = self.execute()
        self.hpc.set_jobs([['230001', 'DONE', self.paths.remote_root('server1')+'/STAGE1/T1', record['execution_name']]])
        settled = self.gateway.reconcile(record['id'])[0]
        self.assertEqual(settled['reservation'], 0)
        self.assertEqual(settled['consumed_core_hours'], 24)
        self.assertEqual(settled['consumption_basis'], 'reserved_upper_bound')
        self.assertEqual(self.gateway.reconcile(record['id']), [])

    def _grant_limit(self, **limits):
        with self.ledger.transaction() as doc:
            doc['grants'][self.grant['id']]['limits'].update(limits)

    def test_active_jobs_and_submission_count_and_retry_limit(self):
        first = self.execute()
        # 同一项目第二个任务，验证预算并发上限不是仅靠任务锁。
        db = self.storage.load_db()
        t2 = copy.deepcopy(db['projects'][0]['tasks'][0])
        t2.update(task_id='t2', remote_dir='STAGE1/T2', dir_path='STAGE1/T2', status='pending', job_id=None)
        db['projects'][0]['tasks'].append(t2)
        self.storage.save_db(db, backup=False)
        self.hpc.write_inputs('STAGE1/T2', {'vasp.lsf': (self.remote/'vasp.lsf').read_text()})
        with self.ledger.transaction() as doc:
            grant = doc['grants'][self.grant['id']]
            grant['task_ids'].append('t2')
            grant['task_bindings']['t2'] = {'remote_dir': self.paths.remote_root('server1')+'/STAGE1/T2', 'task_type': 'opt'}
        with self.assertRaisesRegex(ValueError, '活跃'): self.execute(task_id='t2', idempotency_key='t2')
        self.hpc.set_jobs([['230001', 'DONE', self.paths.remote_root('server1')+'/STAGE1/T1', first['execution_name']]])
        self.gateway.reconcile(first['id'])
        self._grant_limit(max_submissions=1)
        with self.assertRaisesRegex(ValueError, '提交次数'): self.execute(task_id='t2', idempotency_key='t2')
        self.assertEqual(self.hpc.submit_count(), 1)

    def test_explicit_reject_counts_toward_retry_limit(self):
        self.hpc.install_bsub('reject')
        for key in ('first', 'retry'):
            with self.assertRaises(self.jobs.ActionError): self.execute(idempotency_key=key)
        with self.assertRaisesRegex(ValueError, '尝试'): self.execute(idempotency_key='third')
        self.assertEqual(self.hpc.submit_count(), 2)
        self.assertTrue(all(r['reservation'] == 0 for r in self.ledger.read()['actions'].values()))

    def test_unknown_lsf_output_refuses_execution(self):
        os.environ['MOCK_BJOBS_ERROR'] = '1'
        with self.assertRaises(ValueError): self.execute()
        self.assertEqual(self.hpc.submit_count(), 0)

    def test_resource_change_after_preflight_prevents_bsub(self):
        original = self.jobs._core_submit
        def changed(project, task, **kwargs):
            if kwargs.get('execution'):
                (self.remote/'vasp.lsf').write_text('#BSUB -n 240\n#BSUB -W 10:00\n#BSUB -q normal\n')
            return original(project, task, **kwargs)
        with patch.object(self.jobs, '_core_submit', side_effect=changed):
            with self.assertRaises(self.jobs.ActionError): self.execute()
        self.assertEqual(self.hpc.submit_count(), 0)

    def test_restart_subprocess_recovers_job_without_replay(self):
        self.hpc.install_bsub('lost')
        with self.assertRaises(self.jobs.ActionError): self.execute()
        action_id = next(iter(self.ledger.read()['actions']))
        command = ('import sys;sys.path.insert(0,"backend");'
                   'from automation.gateway import reconcile;'
                   f'assert reconcile({action_id!r})[0]["job_id"]=="230001"')
        run = subprocess.run([sys.executable, '-c', command], capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.hpc.submit_count(), 1)

    def test_continuation_follow_up_uses_same_budget_and_child_lock(self):
        # 续算业务仍复用现有实现，模拟其远端复制+子任务登记接缝。
        def continuation(project, task):
            child = copy.deepcopy(task)
            child.update(task_id='child', parent_task_id='t1', dir_path='STAGE1/T1/con1', remote_dir='STAGE1/T1/con1')
            import shutil
            shutil.copytree(self.remote, self.remote/'con1', ignore=shutil.ignore_patterns('con1'))
            db = self.storage.load_db(); db['projects'][0]['tasks'].append(child); self.storage.save_db(db, backup=False)
            return {'action': 'created', 'task_id': 'child'}
        with patch.object(self.jobs, 'core_continuation', side_effect=continuation):
            result = self.execute(action='task.continuation', follow_up='task.submit')
        self.assertEqual(result['status'], 'succeeded')
        self.assertEqual(self.hpc.submit_count(), 1)
        self.assertEqual(len(self.ledger.read()['actions']), 1)
        self.assertEqual(result['reservation'], 24)
        lock = self.scheduler._acquire_task_lock('t1')
        try:
            with self.assertRaises(self.scheduler._TaskBusy): self.scheduler._acquire_task_lock('child')
        finally: self.scheduler._release_task_lock(lock)

    def test_approval_owner_claim_and_parameter_binding(self):
        import pending_actions
        pending_actions.STORE.unlink(missing_ok=True)
        item = pending_actions.create(action='task.submit', payload={'task_id': 't1', 'grant_id': self.grant['id']},
                                      reason='test', requested_by='agent', requested_kind='agent')
        with self.assertRaises(self.permissions.PermissionDenied): pending_actions.approve(item['id'], decided_by='other')
        approved = pending_actions.approve(item['id'], decided_by='owner')
        self.assertEqual(approved['status'], 'approved', approved)
        with self.assertRaises(ValueError): pending_actions.approve(item['id'], decided_by='owner')
        self.assertEqual(self.hpc.submit_count(), 1)
        item2 = pending_actions.create(action='task.submit', payload={'task_id': 't1', 'grant_id': self.grant['id']},
                                       reason='test', requested_by='agent', requested_kind='agent')
        doc = pending_actions._load(); doc['items'][-1]['payload']['follow_up'] = 'task.submit'; pending_actions._save(doc)
        with self.assertRaises(ValueError): pending_actions.approve(item2['id'], decided_by='owner')

    def test_full_app_auth_lifespan_and_no_agent_bypass(self):
        from mock_hpc import ApplicationClient
        import main
        from config import save_settings
        save_settings({'auto_inspection_enabled': False, 'auto_report_enabled': False})
        with ApplicationClient(main.app) as client:
            headers = {'Authorization': 'Bearer '+self.token}
            for path in ('/api/jobs/tasks/t1/submit', '/api/jobs/tasks/t1/continuation', '/api/jobs/tasks/t1/create-frac',
                         '/api/agent-execution/grants', '/api/agent-execution/settings'):
                self.assertEqual(client.post(path, headers=headers, json={}).status_code, 403, path)
            self.assertEqual(client.get('/api/ssh/config', headers=headers).status_code, 403)
            admin_token, _ = self.auth.create_session(self.admin)
            from routers import ssh as ssh_router
            with patch.object(ssh_router, 'load_servers', return_value={'fixture': {'password': 'fixture-secret'}}):
                public = client.get('/api/ssh/config', headers={'Authorization': 'Bearer '+admin_token})
            self.assertEqual(public.status_code, 200)
            self.assertNotIn('fixture-secret', public.text)
            self.assertTrue(public.json()['data']['servers'][0]['password_configured'])

            response = client.post('/api/agent-execution/actions', headers=headers, json={
                'grant_id': self.grant['id'], 'task_id': 't1', 'action': 'task.submit', 'idempotency_key': 'http',
            })
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()['data']['status'], 'succeeded')
            _, empty = self.auth.create_session(self.agent, scope=[])
            self.assertFalse(self.permissions.has_scope(empty, 'write'))
        self.assertEqual(self.hpc.submit_count(), 1)

    def test_two_processes_same_request_never_duplicate(self):
        command = f'''
import sys
sys.path.insert(0, 'backend')
import auth
from automation import gateway, scheduler
from routers import jobs
jobs._schedule_input_sync = lambda *a: None
try:
    result=gateway.execute(user=auth.find_user('agent'), session=auth.get_session({self.session['session_id']!r}),
        grant_id={self.grant['id']!r}, action='task.submit', task_id='t1', idempotency_key='process')
    assert result['status']=='succeeded', result
except scheduler._TaskBusy:
    pass
'''
        workers = [subprocess.Popen([sys.executable, '-c', command], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(2)]
        for process in workers:
            _, error = process.communicate(timeout=15)
            self.assertEqual(process.returncode, 0, error)
        self.assertEqual(self.hpc.submit_count(), 1)

    def test_project_write_failure_after_bsub_retains_job_identity(self):
        from contextlib import contextmanager
        @contextmanager
        def failing_db():
            raise OSError('projects write failed')
            yield
        with patch.object(self.jobs, 'db_transaction', failing_db):
            with self.assertRaises(self.jobs.ActionError): self.execute()
        record = next(iter(self.ledger.read()['actions'].values()))
        self.assertEqual(record['status'], 'unknown')
        self.assertEqual(record['job_id'], '230001')
        self.assertEqual(self.hpc.submit_count(), 1)
        self.gateway.reconcile(record['id'])
        self.assertEqual(self.storage.load_db()['projects'][0]['tasks'][0]['job_id'], '230001')
        self.assertEqual(self.hpc.submit_count(), 1)

    def test_pending_and_exit_lsf_states_use_id_and_directory_not_name(self):
        record = self.execute()
        root = self.paths.remote_root('server1')+'/STAGE1/T1'
        self.hpc.set_jobs([['230001', 'PEND', root, record['execution_name']]])
        self.assertEqual(self.gateway.reconcile(record['id'])[0]['scheduler_state'], 'PEND')
        self.hpc.set_jobs([['230001', 'EXIT', root+'/wrong', 'different-execution']])
        self.assertEqual(self.gateway.reconcile(record['id'])[0]['status'], 'unknown')
        self.hpc.set_jobs([['230001', 'EXIT', root, 'script-defined-name']])
        self.assertTrue(self.gateway.reconcile(record['id'])[0]['job_finished'])
        # 调度器退出没有被当作VASP科学收敛。
        self.assertNotEqual(self.storage.load_db()['projects'][0]['tasks'][0]['status'], 'completed')

    def test_missing_budget_or_agent_grant_change_denied(self):
        for payload in ({}, {'max_cores': 24}, {'max_core_hours': float('nan'), 'max_cores': 24, 'max_walltime_hours': 1}):
            with self.assertRaises(ValueError): self.budget.limits(payload)
        base = '#BSUB -n 24\n#BSUB -W 01:00\n#BSUB -q normal\n'
        with self.assertRaises(ValueError): self.budget.parse_lsf(base + '#BSUB -R "affinity[core(8)]"\n')
        self.assertEqual(self.budget.parse_lsf(base + '#BSUB -R "span[ptile=24]"\n')['cores'], 24)
        with self.assertRaises(self.permissions.PermissionDenied):
            self.gateway.change_grant(self.agent, self.grant['id'], enabled=True)
        with self.ledger.transaction() as doc: doc['enabled'] = False
        with self.assertRaises(ValueError): self.execute()
        self.assertEqual(self.hpc.submit_count(), 0)

    def test_manual_takeover_and_pause_between_preflight_and_execute(self):
        from automation import audit
        audit.AUDIT_FILE.unlink(missing_ok=True)
        with patch.object(self.scheduler, '_manual_takeover', return_value='owner submitted manually'):
            with self.assertRaises(ValueError): self.execute()
        original = self.gateway.strict_audit
        def pause(record, status, reason=''):
            original(record, status, reason)
            if status == 'running': self.gateway.change_grant(self.owner, self.grant['id'], enabled=False)
        with patch.object(self.gateway, 'strict_audit', side_effect=pause):
            with self.assertRaises(ValueError): self.execute()
        self.assertEqual(self.hpc.submit_count(), 0)

    def test_legacy_rule_cannot_bypass_managed_task(self):
        self.scheduler.start()
        result = self.scheduler.submit('task.submit', task_id='t1', wait=True)
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(self.hpc.submit_count(), 0)

    def test_real_continuation_business_then_submit_in_mock_hpc(self):
        (self.remote/'CONTCAR').write_text((self.remote/'POSCAR').read_text())
        (self.remote/'OUTCAR').write_text('mock VASP output, optimization not yet converged\n')
        result = self.execute(action='task.continuation', follow_up='task.submit')
        self.assertEqual(result['status'], 'succeeded')
        self.assertEqual(self.hpc.submit_count(), 1)
        self.assertTrue((self.remote/'con1/POSCAR').is_file())
        self.assertEqual((self.remote/'con1/POSCAR').read_text(), (self.remote/'CONTCAR').read_text())
        tasks = {task['task_id']: task for task in self.storage.load_db()['projects'][0]['tasks']}
        child = tasks[result.get('task_id')] if result.get('task_id') in tasks else None
        created = next(task for task in tasks.values() if task.get('parent_task_id') == 't1')
        self.assertEqual(created['parent_task_id'], 't1')
        # 续算作业号登记在主任务，conN 只保留工作目录身份（2026-10-21 用户口径）。
        self.assertEqual(tasks['t1']['job_id'], '230001')
        self.assertIsNone(created.get('job_id'))
        self.assertEqual(result['reservation'], 24)

    def test_process_crash_after_bsub_before_ledger_completion(self):
        command = f'''
import sys,os
sys.path.insert(0,'backend')
import auth
from automation import gateway
from routers import jobs
jobs._schedule_input_sync=lambda *a:None
original=jobs._core_submit
def crash(project, task, **kw):
    result=original(project,task,**kw)
    if kw.get('execution'): os._exit(17)
    return result
jobs._core_submit=crash
gateway.execute(user=auth.find_user('agent'),session=auth.get_session({self.session['session_id']!r}),
    grant_id={self.grant['id']!r}, action='task.submit',task_id='t1',idempotency_key='crash')
'''
        process = subprocess.run([sys.executable, '-c', command], capture_output=True, text=True, timeout=15)
        self.assertEqual(process.returncode, 17, process.stderr)
        record = next(iter(self.ledger.read()['actions'].values()))
        self.assertEqual(record['status'], 'running')
        recovered = self.gateway.reconcile(record['id'])[0]
        self.assertIn('interrupted', [e['status'] for e in recovered['events']])
        self.assertEqual(recovered['job_id'], '230001')
        self.assertEqual(self.hpc.submit_count(), 1)

    def test_human_confirmation_can_release_unknown_but_agent_cannot(self):
        self.hpc.install_bsub('lost')
        with self.assertRaises(self.jobs.ActionError): self.execute()
        record = next(iter(self.ledger.read()['actions'].values()))
        evidence = '人工核实：已检查调度历史和远端目录，该次没有产生任何作业提交。'
        with self.assertRaises(self.permissions.PermissionDenied):
            self.gateway.resolve_not_submitted(self.agent, record['id'], evidence)
        with self.assertRaises(ValueError):
            self.gateway.resolve_not_submitted(self.owner, record['id'], evidence)
        self.hpc.set_jobs([])  # 模拟由人工外部核实；程序自身不会仅凭查不到自动解除。
        resolved = self.gateway.resolve_not_submitted(self.owner, record['id'], evidence)
        self.assertEqual(resolved['status'], 'failed')
        self.assertEqual(resolved['reservation'], 0)
        self.assertEqual(resolved['resolved_by'], 'owner')

    def test_concurrent_tasks_cannot_overreserve_shared_budget(self):
        db = self.storage.load_db()
        t2 = copy.deepcopy(db['projects'][0]['tasks'][0]);t2.update(task_id='t2', remote_dir='STAGE1/T2', dir_path='STAGE1/T2')
        db['projects'][0]['tasks'].append(t2);self.storage.save_db(db, backup=False)
        self.hpc.write_inputs('STAGE1/T2', {'vasp.lsf': (self.remote/'vasp.lsf').read_text()})
        with self.ledger.transaction() as doc:
            grant = doc['grants'][self.grant['id']];grant['task_ids'].append('t2')
            grant['task_bindings']['t2'] = {'remote_dir': self.paths.remote_root('server1')+'/STAGE1/T2', 'task_type': 'opt'}
            grant['limits'].update(max_active_jobs=2, max_core_hours=24)
        def submit(tid):
            try: return self.execute(task_id=tid, idempotency_key=tid)['status']
            except ValueError: return 'blocked'
        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(submit, ['t1', 't2']))
        self.assertEqual(statuses.count('succeeded'), 1)
        self.assertEqual(self.hpc.submit_count(), 1)
        self.assertEqual(sum(a['reservation'] for a in self.ledger.read()['actions'].values()), 24)

    def test_global_dry_run_not_overridden_by_legacy_request(self):
        self.store.save_settings({'dry_run': True})
        result = self.scheduler.submit('task.submit', task_id='t1', dry_run=False)
        self.assertEqual(result['status'], 'dry_run')
        self.assertEqual(self.hpc.submit_count(), 0)

    def test_abandoned_prepared_action_not_replayed(self):
        with self.ledger.transaction() as doc: doc['grants'] = {}
        record = self.gateway.prepare_legacy({'task_id': 't1', 'action': 'task.submit', 'run_id': 'queued-before-crash'})
        self.ledger.update(record['id'], owner_pid=0, owner_token=None)
        recovered = self.gateway.reconcile(record['id'])[0]
        self.assertEqual(recovered['status'], 'failed')
        self.assertFalse(recovered['attempted'])
        self.assertEqual(self.hpc.submit_count(), 0)

    def test_event_id_deduplicates_same_event_not_future_schedule(self):
        from automation import events
        self.assertEqual(events._event_id({'run_id': 'inspection-1'}), 'inspection-1')
        first = events._event_id({'schedule_id': 'daily', 'fired_at': 'day1'})
        second = events._event_id({'schedule_id': 'daily', 'fired_at': 'day2'})
        self.assertNotEqual(first, second)

    def test_purged_lsf_history_releases_the_directory(self):
        record = self.execute()
        self.hpc.set_jobs([])
        released = self.gateway.reconcile(record['id'])[0]
        # LSF 查询成功但完全没有这个作业：视为未提交/已清理，释放目录占用，不再永久 unknown。
        self.assertTrue(released.get('released'))
        self.assertEqual(released['status'], 'failed')
        self.assertEqual(released['reservation'], 0)
        self.assertIsNone(self.gateway._unresolved(self.ledger.read(), 't1',
                                                   directory=record['plan']['work_dir']))
        self.assertEqual(self.hpc.submit_count(), 1)

    def _old_job(self):
        self.db['projects'][0]['tasks'][0]['job_id'] = '751321'
        self.storage.save_db(self.db, backup=False)
        return self.db['projects'][0], self.db['projects'][0]['tasks'][0]

    def _confirm_old_job(self):
        review = self.gateway.prior_job_review(self.owner, 't1')
        return self.gateway.confirm_prior_job_finished(self.owner, 't1', review['job_id'], review['review_fingerprint'],
            '核对旧作业751321的LSF结束回执、工作目录和结束时间，确认已经结束；未声称VASP收敛。')

    def test_old_job_identity_does_not_gate_the_directory_check(self):
        project, task = self._old_job()
        directory = self.paths.resolve_remote_path('server1', task['remote_dir'])
        # 新口径：只认目录冲突，旧作业身份不再阻止提交。
        self.gateway.assert_remote_idle(project, task, directory, [])
        (self.remote/'751321.out').write_text(f'Subject: Job 751321: <T1> in cluster <fixture> Done\n<{directory}> was used as the working directory.\nTerminated at test time\n<script>never execute</script>')
        review = self.gateway.prior_job_review(self.owner, 't1')
        self.assertTrue(review['receipts'])
        self.assertIn('结束时间test time', review['confirmation_summary'])
        foreign = [{'directory': directory, 'text': f'Subject: Job 751322: <T1> in cluster <fixture> Done\n<{directory}> was used as the working directory.\nTerminated at test time'}]
        self.assertEqual(self.gateway._receipt_confirmation_summary(self.gateway._completion_binding(project, task), foreign), '')

    def test_only_the_exact_directory_blocks_a_new_job(self):
        project, task = self._old_job(); self._confirm_old_job()
        directory = self.paths.resolve_remote_path('server1', task['remote_dir'])
        # 同一目录有活跃作业 → 阻止
        with self.assertRaisesRegex(ValueError, '同一作业目录'):
            self.gateway.assert_remote_idle(project, task, directory, [{'job_id':'751321','state':'RUN','directory':directory,'name':'old'}])
        with self.assertRaisesRegex(ValueError, '同一作业目录'):
            self.gateway.assert_remote_idle(project, task, directory+'/con2', [{'job_id':'999','state':'RUN','directory':directory+'/con2','name':'unregistered'}])
        # 父目录/兄弟续算目录/未知目录都不再扩散阻止
        self.gateway.assert_remote_idle(project, task, directory+'/con2', [{'job_id':'999','state':'RUN','directory':directory,'name':'root'}])
        self.gateway.assert_remote_idle(project, task, directory+'/con2', [{'job_id':'999','state':'RUN','directory':directory+'/con9','name':'sibling'}])
        self.gateway.assert_remote_idle(project, task, directory, [{'job_id':'999','state':'RUN','directory':'-','name':'unknown'}])
        self.gateway.assert_remote_idle(project, {**task,'job_id':'751322'}, directory, [])
        with patch.object(self.gateway, 'server_signature', return_value='changed-target'):
            self.gateway.assert_remote_idle(project, task, directory, [])

    def test_old_job_confirmation_rechecks_lsf_and_rejects_stale_dialog(self):
        project, task = self._old_job()
        review = self.gateway.prior_job_review(self.owner, 't1')
        self.hpc.set_jobs([['751321','RUN',str(self.remote),'T1']])
        with self.assertRaises(ValueError):
            self.gateway.confirm_prior_job_finished(self.owner, 't1', review['job_id'], review['review_fingerprint'], '已核对原作业的回执和运行目录及其结束时间，人工确认结束。')
        self.hpc.set_jobs([])
        task['job_id'] = '751322'; self.storage.save_db(self.db, backup=False)
        with self.assertRaisesRegex(ValueError, '身份'):
            self.gateway.confirm_prior_job_finished(self.owner, 't1', review['job_id'], review['review_fingerprint'], '已核对原作业的回执和运行目录及其结束时间，人工确认结束。')

    def test_old_job_confirmation_permissions_evidence_and_audit_failure(self):
        self._old_job()
        review = self.gateway.prior_job_review(self.owner, 't1')
        evidence = '已核对旧作业LSF回执、运行目录和结束时间，人工确认已经结束。'
        for user in (self.agent, self.other):
            with self.assertRaises(self.permissions.PermissionDenied):
                self.gateway.confirm_prior_job_finished(user, 't1', review['job_id'], review['review_fingerprint'], evidence)
        with self.assertRaises(ValueError):
            self.gateway.confirm_prior_job_finished(self.owner, 't1', review['job_id'], review['review_fingerprint'], '查不到')
        with patch('automation.audit.write', side_effect=OSError('audit failure')):
            with self.assertRaises(OSError): self._confirm_old_job()
        self.assertFalse(any(a.get('finished_confirmation') for a in self.ledger.read()['actions'].values()))
        with patch.object(self.unknown, 'jobs', side_effect=ValueError('LSF query failed')):
            with self.assertRaises(ValueError): self._confirm_old_job()
        self.assertEqual(self.hpc.submit_count(), 0)

    def test_prior_job_http_requires_explicit_human_confirmation(self):
        from mock_hpc import ApplicationClient
        import main
        from config import save_settings
        self._old_job()
        save_settings({'auto_inspection_enabled': False, 'auto_report_enabled': False})
        owner_token, _ = self.auth.create_session(self.owner)
        other_token, _ = self.auth.create_session(self.other)
        path = '/api/agent-execution/tasks/t1/prior-job'
        with ApplicationClient(main.app) as client:
            self.assertEqual(client.get(path).status_code, 401)
            self.assertEqual(client.get(path, headers={'Authorization':'Bearer '+other_token}).status_code, 403)
            headers = {'Authorization':'Bearer '+owner_token}
            response = client.get(path, headers=headers)
            self.assertEqual(response.status_code, 200, response.text)
            review = response.json()['data']
            payload = {'confirmed_finished': True, 'expected_job_id': review['job_id'], 'review_fingerprint': review['review_fingerprint'],
                       'evidence': '人工核对旧作业的LSF结束回执、工作目录和结束时间，确认作业结束。'}
            self.assertEqual(client.post(path+'/confirm-finished', headers={'Authorization':'Bearer '+self.token}, json=payload).status_code, 403)
            self.assertEqual(client.post(path+'/confirm-finished', headers=headers, json={**payload,'confirmed_finished':False}).status_code, 409)
            response = client.post(path+'/confirm-finished', headers=headers, json=payload)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(response.json()['data']['job_finished'])
        self.assertEqual(self.hpc.submit_count(), 0)

    def test_bsub_receives_immutable_budgeted_script(self):
        original = (self.remote/'vasp.lsf').read_text()
        with patch.dict(os.environ, {'MOCK_CHANGE_SCRIPT_ON_BSUB': '1'}):
            result = self.execute()
        received = (self.hpc.root/'_mock_bsub_stdin').read_text()
        self.assertEqual(received, original)
        self.assertIn('-n 240', (self.remote/'vasp.lsf').read_text())
        self.assertEqual(result['resources']['cores'], 24)
        self.assertEqual(self.hpc.submit_count(), 1)

    def test_short_action_run_visible_after_scheduler_restart(self):
        # 新受控动作也可通过旧管理员run查询接口读取，历史记录保留兼容。
        record = self.execute()
        visible = self.scheduler.get_run(record['id'])
        self.assertEqual(visible['status'], 'success')
        self.assertEqual(visible['result']['job_id'], '230001')
        self.assertTrue(any(r['run_id'] == record['id'] for r in self.scheduler.list_runs()))

    def test_inactive_new_grant_does_not_change_legacy_automation(self):
        grant = self.gateway.create_grant(self.owner, {
            'agent_username': 'agent', 'task_ids': ['t1'], 'allowed_actions': ['task.submit'], 'queue': 'normal',
            'limits': {'max_cores': 24, 'max_core_hours': 24, 'max_walltime_hours': 1},
        })
        self.assertFalse(grant['enabled'])
        self.assertFalse(grant['managed'])
        with self.ledger.transaction() as doc: doc['grants'] = {grant['id']: grant}
        record = self.gateway.prepare_legacy({'task_id': 't1', 'action': 'task.submit', 'run_id': 'unmanaged-rule'})
        self.assertTrue(record['legacy'])
        self.assertEqual(self.hpc.submit_count(), 0)

    def test_changed_server_or_task_target_invalidates_grant(self):
        with patch.object(self.gateway, 'load_servers', return_value={'server1': {'host': 'different-cluster'}}):
            with self.assertRaises(self.permissions.PermissionDenied): self.execute()
        db = self.storage.load_db();db['projects'][0]['tasks'][0]['remote_dir'] = 'STAGE1/elsewhere'
        self.storage.save_db(db, backup=False)
        with self.assertRaises(self.permissions.PermissionDenied): self.execute()
        self.assertEqual(self.hpc.submit_count(), 0)

    def _terminal_rows(self, record, state='EXIT'):
        return [{'job_id': record['job_id'], 'state': state,
                 'directory': record['plan']['work_dir'], 'name': record['execution_name']}]

    def _stop_with_rows(self, rows):
        with patch.object(self.jobs.ssh, 'run_remote', return_value={'exit_code': 0, 'stdout': 'Job <230001> is being terminated'}), \
             patch.object(self.unknown, 'jobs', return_value=rows):
            return self.jobs.stop_task('t1')

    def test_stop_updates_ledger_and_task_from_receipt(self):
        record = self.execute()
        response = self._stop_with_rows(self._terminal_rows(record))
        self.assertFalse(response['data']['stop_pending'])
        self.assertTrue(self.ledger.get(record['id'])['job_finished'])
        task = self.storage.load_db()['projects'][0]['tasks'][0]
        self.assertEqual(task['status'], 'pending')
        self.assertIsNone(task['job_id'])
        self.assertIsNone(self.gateway._unresolved(self.ledger.read(), 't1'))
        self.assertEqual(self.hpc.submit_count(), 1)

    def test_stop_uses_receipt_when_local_status_is_stale(self):
        record = self.execute()
        for status, raw, exit_code in (
                ('pending', f'Job <{record["job_id"]}>: Job has already finished', 255),
                ('unconverged', f'Job <{record["job_id"]}> is being terminated', 0)):
            with self.subTest(status=status):
                db = self.storage.load_db()
                db['projects'][0]['tasks'][0].update(status=status, job_id=record['job_id'])
                self.storage.save_db(db, backup=False)
                with patch.object(self.jobs.ssh, 'run_remote', return_value={
                        'exit_code': exit_code, 'stdout': raw}) as remote, \
                     patch.object(self.unknown, 'jobs', return_value=self._terminal_rows(record)):
                    response = self.jobs.stop_task('t1')
                self.assertFalse(response['data']['stop_pending'])
                self.assertEqual(response['data']['already_finished'], status == 'pending')
                self.assertIn('bkill ' + record['job_id'], remote.call_args.args[1])
                task = self.storage.load_db()['projects'][0]['tasks'][0]
                self.assertEqual(task['status'], status)
                self.assertIsNone(task['job_id'])
        self.assertEqual(self.hpc.submit_count(), 1)

    def test_stop_without_recorded_job_is_idempotent_and_does_not_contact_remote(self):
        db = self.storage.load_db()
        before = self.ledger.read()
        with patch.object(self.jobs.ssh, 'run_remote', side_effect=AssertionError('没有作业号不发远端命令')):
            for _ in range(2):
                response = self.jobs.stop_task('t1')
                self.assertTrue(response['data']['no_job'])
                self.assertIsNone(response['data']['job_id'])
                self.assertEqual(response['data']['new_status'], 'pending')
        self.assertEqual(self.storage.load_db(), db)
        self.assertEqual(self.ledger.read(), before)
        self.assertEqual(self.hpc.submit_count(), 0)

    def test_stale_status_does_not_hide_stop_failure(self):
        record = self.execute()
        db = self.storage.load_db()
        db['projects'][0]['tasks'][0]['status'] = 'pending'
        self.storage.save_db(db, backup=False)
        with patch.object(self.jobs.ssh, 'run_remote', return_value={
                'exit_code': 1, 'stderr': 'bkill denied'}):
            response = self.jobs.stop_task('t1')
        self.assertEqual(response.status_code, 500)
        self.assertEqual(self.storage.load_db(), db)
        self.assertFalse(self.ledger.get(record['id']).get('job_finished'))

    def test_stop_closes_unknown_action_from_receipt(self):
        record = self.execute()
        self.ledger.update(record['id'], status='unknown', reason='对账失败：LSF作业目录与提交快照不符')
        with patch.object(self.jobs.ssh, 'run_remote', return_value={
                'exit_code': 0, 'stdout': f'Job <{record["job_id"]}> is being terminated'}), \
             patch.object(self.unknown, 'jobs', return_value=self._terminal_rows(record)):
            response = self.jobs.stop_task('t1')
        self.assertFalse(response['data']['stop_pending'])
        action = self.ledger.get(record['id'])
        self.assertEqual(action['status'], 'succeeded')
        self.assertTrue(action['job_finished'])
        self.assertEqual(action['scheduler_state'], 'EXIT')
        self.assertEqual(action['reservation'], 0)
        self.assertEqual(action['consumed_core_hours'], 24)
        self.assertIsNone(self.gateway._unresolved(self.ledger.read(), 't1'))
        self.assertEqual(self.hpc.submit_count(), 1)

    def test_reconcile_repairs_saved_stop_receipt_without_touching_newer_job(self):
        record = self.execute()
        reason = 'bkill 已确认终止：Job <230001> is being terminated'
        self.ledger.update(record['id'], status='unknown', job_finished=True, scheduler_state='EXIT',
                           stop_confirmed_by='bkill', reservation=0, consumed_core_hours=24,
                           reason=reason)
        with self.ledger.transaction() as doc:
            doc['actions']['newer'] = {**copy.deepcopy(record), 'id': 'newer', 'job_id': '230002',
                                       'status': 'succeeded', 'job_finished': False}
        db = self.storage.load_db()
        db['projects'][0]['tasks'][0].update(job_id='230002', status='running')
        self.storage.save_db(db, backup=False)
        with patch.object(self.unknown, 'jobs', side_effect=AssertionError('已有停止回执不查询LSF')):
            repaired = self.gateway.reconcile(record['id'])
            self.assertEqual(len(repaired), 1)
            self.assertEqual(self.gateway.reconcile(record['id']), [])
        action = self.ledger.get(record['id'])
        self.assertEqual(action['status'], 'succeeded')
        self.assertEqual(action['reason'], reason)
        self.assertEqual(action['consumed_core_hours'], 24)
        self.assertEqual(self.storage.load_db(), db)
        doc = self.ledger.read()
        self.assertEqual(self.gateway._unresolved(doc, 't1')['id'], 'newer')
        del doc['actions']['newer']
        self.assertIsNone(self.gateway._unresolved(doc, 't1'))
        self.assertEqual(self.hpc.submit_count(), 1)

    def test_reconcile_does_not_release_finished_unknown_without_stop_receipt(self):
        record = self.execute()
        self.ledger.update(record['id'], status='unknown', job_finished=True,
                           scheduler_state='EXIT', reservation=0)
        with patch.object(self.unknown, 'jobs', side_effect=AssertionError('不重复查询已结束作业')):
            self.assertEqual(self.gateway.reconcile(record['id']), [])
        self.assertEqual(self.ledger.get(record['id'])['status'], 'unknown')
        self.assertIsNotNone(self.gateway._unresolved(self.ledger.read(), 't1'))

    def test_stop_receipt_updates_state_without_query_and_submit_checks_directory(self):
        record = self.execute()
        with patch.object(self.jobs.ssh, 'run_remote', return_value={
                'exit_code': 0, 'stdout': 'Job <230001> is being terminated'}) as remote, \
             patch.object(self.unknown, 'jobs', side_effect=AssertionError('停止不查询LSF')) as query:
            response = self.jobs.stop_task('t1')
        remote.assert_called_once()
        query.assert_not_called()
        self.assertFalse(response['data']['stop_pending'])
        task = self.storage.load_db()['projects'][0]['tasks'][0]
        self.assertEqual(task['status'], 'pending')
        self.assertIsNone(task['job_id'])
        action = self.ledger.get(record['id'])
        self.assertTrue(action['job_finished'])
        self.assertEqual(action['reservation'], 0)
        self.assertEqual(action['consumed_core_hours'], 24)
        project, current = self.gateway.actions.load_task('t1')
        with patch.object(self.unknown, 'jobs', return_value=self._terminal_rows(record, 'RUN')) as query:
            with self.assertRaisesRegex(ValueError, '仍有活跃作业'):
                self.gateway.safe_submit(project, current)
        query.assert_called_once()
        self.assertEqual(self.hpc.submit_count(), 1)
        # 当前目录无作业即可提交，旧本地作业号、停止标记和其他目录作业不阻止。
        rows = self._terminal_rows(record, 'RUN'); rows[0]['directory'] += '/other'
        project, current = self.gateway.actions.load_task('t1')
        with patch.object(self.unknown, 'jobs', return_value=rows) as query:
            result = self.gateway.safe_submit(project, current)
        query.assert_called_once()
        self.assertTrue(result['job_id'])
        self.assertEqual(self.hpc.submit_count(), 2)

    def test_stop_does_not_depend_on_lsf_query_availability(self):
        record = self.execute()
        with patch.object(self.jobs.ssh, 'run_remote', return_value={
                'exit_code': 0, 'stdout': 'Job <230001> is being terminated'}), \
             patch.object(self.unknown, 'jobs', side_effect=ValueError('LSF unavailable')) as query:
            response = self.jobs.stop_task('t1')
        query.assert_not_called()
        self.assertFalse(response['data']['stop_pending'])
        self.assertIsNone(self.storage.load_db()['projects'][0]['tasks'][0]['job_id'])
        self.assertTrue(self.ledger.get(record['id'])['job_finished'])

    def test_stop_rejected_does_not_reset_task_or_release_ledger(self):
        record = self.execute()
        with patch.object(self.jobs.ssh, 'run_remote', return_value={'exit_code': 1, 'stderr': 'bkill denied'}):
            response = self.jobs.stop_task('t1')
        self.assertEqual(response.status_code, 500)
        self.assertEqual(self.storage.load_db()['projects'][0]['tasks'][0]['job_id'], record['job_id'])
        self.assertFalse(self.ledger.get(record['id']).get('job_finished'))

    def test_stop_missing_job_finishes_local_state_without_polling_or_science_claim(self):
        record = self.execute()
        self.ledger.update(record['id'], status='unknown', reason='旧作业待对账')
        with patch.object(self.jobs.ssh, 'run_remote', return_value={
                'exit_code': 255, 'stderr': f'Job <{record["job_id"]}>: No matching job found'}), \
             patch.object(self.unknown, 'jobs', side_effect=AssertionError('不额外轮询LSF')):
            response = self.jobs.stop_task('t1')
        self.assertTrue(response['data']['job_not_found'])
        self.assertFalse(response['data']['stop_pending'])
        task = self.storage.load_db()['projects'][0]['tasks'][0]
        self.assertEqual(task['status'], 'pending')
        self.assertIsNone(task['job_id'])
        action = self.ledger.get(record['id'])
        self.assertEqual(action['status'], 'succeeded')
        self.assertTrue(action['job_finished'])
        self.assertEqual(action['reservation'], 0)
        self.assertEqual(action['scheduler_state'], 'NOT_FOUND')
        self.assertEqual(action['stop_confirmed_by'], 'bkill_not_found')

    def test_stop_only_accepts_explicit_missing_job_receipt(self):
        record = self.execute()
        for error in ('bkill: command not found', 'Permission denied', 'Connection timed out',
                      'Job <999999999>: No matching job found',
                      'No matching job found\nUnable to contact mbatchd'):
            with self.subTest(error=error), patch.object(self.jobs.ssh, 'run_remote',
                    return_value={'exit_code': 1, 'stderr': error}):
                response = self.jobs.stop_task('t1')
                self.assertEqual(response.status_code, 500)
                self.assertEqual(self.storage.load_db()['projects'][0]['tasks'][0]['job_id'], record['job_id'])
                self.assertFalse(self.ledger.get(record['id']).get('job_finished'))

    def test_unresolved_actions_only_block_their_own_directory(self):
        doc = {'actions': {'a1': {
            'id': 'a1', 'family_id': 't1', 'status': 'running',
            'plan': {'work_dir': '/remote/T1'}, 'reservation': 24, 'job_id': '751321',
            'job_finished': False}}}
        # 同族但不同目录：允许 conN 与 root 同时存在
        self.assertIsNone(self.gateway._unresolved(doc, 't1', directory='/remote/T1/con1'))
        # 同一目录：仍然拦截
        self.assertIsNotNone(self.gateway._unresolved(doc, 't1', directory='/remote/T1'))
        # 不传目录时保持保守的家庭级拦截
        self.assertIsNotNone(self.gateway._unresolved(doc, 't1'))

    def test_continuation_owner_is_the_parent_task(self):
        db = self.storage.load_db()
        db['projects'][0]['tasks'].append({
            'task_id': 't1_con1', 'task_type': 'opt', 'status': 'pending', 'model_name': 'T1_con1',
            'remote_dir': 'STAGE1/T1/con1', 'dir_path': 'STAGE1/T1/con1',
            'parent_task_id': 't1', 'input_state': {}})
        self.storage.save_db(db, backup=False)
        project, con = self.gateway.actions.load_task('t1_con1')
        owner = self.jobs._family_owner_task(project, con)
        self.assertEqual(owner['task_id'], 't1')

    def test_continuation_submit_registers_job_on_parent_task(self):
        self.hpc.write_inputs('STAGE1/T1/con1')
        db = self.storage.load_db()
        db['projects'][0]['tasks'].append({
            'task_id': 't1_con1', 'task_type': 'opt', 'status': 'pending', 'model_name': 'T1_con1',
            'remote_dir': 'STAGE1/T1/con1', 'dir_path': 'STAGE1/T1/con1',
            'parent_task_id': 't1', 'input_state': {}})
        self.storage.save_db(db, backup=False)
        project, con = self.gateway.actions.load_task('t1_con1')
        result = self.jobs.core_submit(project, con)
        tasks = {task['task_id']: task for task in self.storage.load_db()['projects'][0]['tasks']}
        # 续算目录提交的作业号登记在主任务；conN 自己只保留目录身份。
        self.assertEqual(tasks['t1']['job_id'], result['job_id'])
        self.assertEqual(tasks['t1']['status'], 'queued')
        self.assertIsNone(tasks['t1_con1'].get('job_id'))

    def test_running_jobs_match_automation_execution_names(self):
        from dashboard import build_running_tasks
        record = self.execute()
        snapshot = {'jobs': [
            {'job_id': '999999', 'name': record['execution_name'], 'status': 'RUN', 'queue': 'normal', 'cores': 24},
            {'job_id': '888888', 'name': 'unknown-job', 'status': 'RUN', 'queue': 'normal', 'cores': 24},
        ]}
        rows = {row['job_name']: row for row in build_running_tasks(self.storage.load_db(), snapshot)}
        self.assertEqual(rows[record['execution_name']]['task_id'], 't1')
        self.assertEqual(rows[record['execution_name']]['project_name'], 'STAGE1')
        self.assertEqual(rows['unknown-job']['project_name'], '未登记任务')

    def test_submit_preflight_checks_four_non_empty_inputs(self):
        text = '\n'.join(self.jobs._submit_preflight_lines('opt', 'vasp.lsf'))
        for name in ('POSCAR', 'INCAR', 'KPOINTS', 'POTCAR'):
            self.assertIn(name, text)
        self.assertIn('[ -s "$f" ]', text)
        neb = '\n'.join(self.jobs._submit_preflight_lines('neb', 'vasp.lsf'))
        self.assertIn('POSCAR', neb)
        self.assertIn('IMAGES', neb)

    def test_manual_submit_ignores_history_but_blocks_in_flight(self):
        doc = {'actions': {
            'old': {'id': 'old', 'family_id': 't1', 'status': 'unknown',
                    'plan': {'work_dir': '/remote/T1'}, 'job_id': '1', 'job_finished': None, 'reservation': 0},
            'old2': {'id': 'old2', 'family_id': 't1', 'status': 'succeeded',
                     'plan': {'work_dir': '/remote/T1'}, 'job_id': '2', 'job_finished': None, 'reservation': 24},
        }}
        # 历史 UNKNOWN / 旧作业号不再要求人工复核
        self.assertIsNone(self.gateway._unresolved(doc, 't1', directory='/remote/T1', in_flight_only=True))
        # 但“提交正在进行中”仍然串行
        doc['actions']['live'] = {'id': 'live', 'family_id': 't1', 'status': 'prepared',
                                  'plan': {'work_dir': '/remote/T1'}}
        blocked = self.gateway._unresolved(doc, 't1', directory='/remote/T1', in_flight_only=True)
        self.assertEqual(blocked['id'], 'live')

    def test_submit_check_syncs_task_back_to_running(self):
        record = self.execute()
        db = self.storage.load_db()
        task = db['projects'][0]['tasks'][0]
        task['status'] = 'pending'
        task['job_id'] = None
        self.storage.save_db(db, backup=False)
        project, current = self.gateway.actions.load_task('t1')
        rows = self._terminal_rows(record, 'RUN')
        with self.assertRaisesRegex(ValueError, '仍有活跃作业'):
            self.gateway.check_idle_or_sync(project, current, record['plan']['work_dir'], rows)
        current = self.storage.load_db()['projects'][0]['tasks'][0]
        # 同目录作业还在跑：本地状态同步回运行中，前端提交置灰、停止可点。
        self.assertEqual(current['status'], 'running')
        self.assertEqual(current['job_id'], record['job_id'])
        # PEND 同步为排队中
        db = self.storage.load_db()
        c = db['projects'][0]['tasks'][0]
        c['status'] = 'pending'
        c['job_id'] = None
        self.storage.save_db(db, backup=False)
        project, current = self.gateway.actions.load_task('t1')
        with self.assertRaisesRegex(ValueError, '仍有活跃作业'):
            self.gateway.check_idle_or_sync(project, current, record['plan']['work_dir'],
                                            self._terminal_rows(record, 'PEND'))
        self.assertEqual(self.storage.load_db()['projects'][0]['tasks'][0]['status'], 'queued')
        for state in ('WAIT', 'PROV'):
            with self.subTest(state=state), self.assertRaisesRegex(ValueError, '仍有活跃作业'):
                self.gateway.check_idle_or_sync(project, current, record['plan']['work_dir'],
                                                self._terminal_rows(record, state))
            self.assertEqual(self.storage.load_db()['projects'][0]['tasks'][0]['status'], 'queued')
            with patch.object(self.unknown, 'jobs', return_value=self._terminal_rows(record, state)):
                self.gateway.reconcile()
            self.assertEqual(self.storage.load_db()['projects'][0]['tasks'][0]['status'], 'queued')

    def test_previous_stop_intent_does_not_skip_bkill_receipt(self):
        record = self.execute()
        with self.storage.db_transaction() as db:
            db['projects'][0]['tasks'][0].update(stop_requested_at='old', stop_requested_job_id=record['job_id'])
        with patch.object(self.jobs.ssh, 'run_remote', return_value={
                'exit_code': 255, 'stdout': f'Job <{record["job_id"]}>: Job has finished'}) as remote, \
             patch.object(self.unknown, 'jobs', side_effect=AssertionError('停止不查询LSF')):
            response = self.jobs.stop_task('t1')
        remote.assert_called_once()
        self.assertIn('bkill '+record['job_id'], remote.call_args.args[1])
        self.assertTrue(response['data']['already_finished'])
        task = self.storage.load_db()['projects'][0]['tasks'][0]
        self.assertIsNone(task['job_id'])
        self.assertIsNone(task.get('stop_requested_at'))

    def test_bkill_failure_keeps_local_state(self):
        record = self.execute()
        def remote(command, *args, **kwargs):
            return {'exit_code': 1, 'stdout': 'Job <999> is not running', 'stderr': ''}
        with patch.object(self.jobs.ssh, 'run_remote', side_effect=remote):
            response = self.jobs.stop_task('t1')
        self.assertEqual(response.status_code, 500)
        task = self.storage.load_db()['projects'][0]['tasks'][0]
        self.assertEqual(task['job_id'], record['job_id'])
        self.assertIn(task['status'], ('queued', 'running'))

    def test_stop_uses_same_family_lock_as_submit(self):
        self.execute()
        lock = self.scheduler._acquire_task_lock('t1')
        try:
            with patch.object(self.jobs.ssh, 'run_remote') as remote:
                response = self.jobs.stop_task('t1')
            self.assertEqual(response.status_code, 409)
            remote.assert_not_called()
        finally:
            self.scheduler._release_task_lock(lock)

    def test_natural_completion_releases_budget_without_changing_science_status(self):
        record = self.execute()
        db = self.storage.load_db(); task = db['projects'][0]['tasks'][0]
        task.update(status='completed', last_energy=-123.45)
        self.storage.save_db(db, backup=False)
        with patch.object(self.unknown, 'jobs', return_value=self._terminal_rows(record, 'DONE')):
            self.gateway.reconcile(task_id='t1')
            self.gateway.reconcile(task_id='t1')
        task = self.storage.load_db()['projects'][0]['tasks'][0]
        result = self.ledger.get(record['id'])
        self.assertEqual(task['status'], 'completed')
        self.assertEqual(task['last_energy'], -123.45)
        self.assertEqual(result['reservation'], 0)
        self.assertEqual(result['consumed_core_hours'], 24)

    def test_manual_submit_empty_queue_stderr_and_real_query_error(self):
        bjobs = self.hpc.bin_dir / 'bjobs'
        self.addCleanup(bjobs.write_bytes, bjobs.read_bytes())
        project, task = self.gateway.actions.load_task('t1')
        with self.jobs._task_action_lock('t1'):
            for code in (0, 2):
                bjobs.write_text(f'#!/bin/bash\necho "No job found" >&2\necho "LSF error" >&2\nexit {code}\n')
                with self.assertRaises(self.jobs.ActionError):
                    self.jobs.core_submit(project, task)
                self.assertEqual(self.hpc.submit_count(), 0)
            bjobs.write_text('#!/bin/bash\necho "No unfinished job found." >&2\nexit 1\n')
            self.assertEqual(self.unknown.jobs('server1'), [])
            bjobs.write_text('#!/bin/bash\necho "No job found" >&2\nexit 0\n')
            self.assertEqual(self.jobs.core_submit(project, task)['new_status'], 'queued')
            self.assertEqual(self.hpc.submit_count(), 1)

    def test_manual_submit_only_blocks_active_jobs_in_exact_directory(self):
        project, task = self.gateway.actions.load_task('t1')
        target = self.gateway.snapshot_plan(project, task)['work_dir']
        with self.jobs._task_action_lock('t1'):
            for state in ('RUN', 'PEND', 'SSUSP', 'PSUSP', 'USUSP'):
                self.hpc.set_jobs([['123', state, target, 'other']])
                with self.subTest(state=state), self.assertRaisesRegex(self.jobs.ActionError, '仍有活跃作业'):
                    self.jobs.core_submit(project, task)
                self.assertEqual(self.hpc.submit_count(), 0)
            self.hpc.set_jobs([['123', 'RUN', target + '/con1', 'other'],
                               ['456', 'DONE', target, 'old']])
            self.assertEqual(self.jobs.core_submit(project, task)['new_status'], 'queued')
            self.assertEqual(self.hpc.submit_count(), 1)

    def test_manual_submit_only_checks_current_directory_not_old_records(self):
        # 普通人工提交路径不会因为旧台账仍未更新而永久阻塞。
        record = self.execute()
        db = self.storage.load_db(); db['projects'][0]['tasks'][0].update(status='pending', job_id=None)
        self.storage.save_db(db, backup=False)
        self.hpc.set_jobs([[record['job_id'], 'EXIT', record['plan']['work_dir'], record['execution_name']]])
        with self.jobs._task_action_lock('t1'), \
             patch.object(self.gateway, 'reconcile', side_effect=AssertionError('提交不先对账历史记录')), \
             patch.object(self.unknown, 'jobs', wraps=self.unknown.jobs) as query:
            project, task = self.gateway.actions.load_task('t1')
            result = self.jobs.core_submit(project, task)
        query.assert_called_once()
        self.assertEqual(result['new_status'], 'queued')
        self.assertEqual(self.hpc.submit_count(), 2)

    def test_terminal_reconcile_does_not_restore_stopped_job_id(self):
        record = self.execute()
        db = self.storage.load_db(); db['projects'][0]['tasks'][0].update(status='pending', job_id=None)
        self.storage.save_db(db, backup=False)
        with patch.object(self.unknown, 'jobs', return_value=self._terminal_rows(record)):
            self.gateway.reconcile(task_id='t1')
        self.assertIsNone(self.storage.load_db()['projects'][0]['tasks'][0]['job_id'])

    def test_old_active_reconcile_does_not_overwrite_newer_submission_same_second(self):
        record = self.execute()
        with self.ledger.transaction() as doc:
            newer = copy.deepcopy(record)
            newer.update(id='act_newer', job_id='230002')
            doc['actions'][newer['id']] = newer
        db = self.storage.load_db(); db['projects'][0]['tasks'][0].update(status='queued', job_id=None)
        self.storage.save_db(db, backup=False)
        with patch.object(self.unknown, 'jobs', return_value=self._terminal_rows(record, 'RUN')):
            self.gateway.reconcile(record['id'])
        self.assertIsNone(self.storage.load_db()['projects'][0]['tasks'][0]['job_id'])

    def test_reconcile_refuses_changed_server_or_mismatched_directory(self):
        record = self.execute()
        with patch.object(self.gateway, 'load_servers', return_value={'server1': {'host': 'other'}}), \
             patch.object(self.unknown, 'jobs') as remote:
            self.gateway.reconcile(record['id'])
            remote.assert_not_called()
        self.assertFalse(self.ledger.get(record['id']).get('job_finished'))
        rows = self._terminal_rows(record); rows[0]['directory'] += '/wrong'
        with patch.object(self.unknown, 'jobs', return_value=rows):
            self.gateway.reconcile(record['id'])
        self.assertFalse(self.ledger.get(record['id']).get('job_finished'))
        self.assertEqual(self.hpc.submit_count(), 1)

    def test_inspection_event_reconciles_manual_job_without_enabling_execution(self):
        from automation import events, opt_loop
        record = self.execute()
        self.store.save_settings({'enabled': False})
        with patch.object(self.unknown, 'jobs', return_value=self._terminal_rows(record)), \
             patch.object(opt_loop, 'inspection_event'):
            events._handle({'type': 'inspection_completed', 'task_id': 't1'})
        self.assertTrue(self.ledger.get(record['id'])['job_finished'])
        self.assertEqual(self.hpc.submit_count(), 1)

    def test_legacy_stop_without_ledger_updates_from_receipt(self):
        db = self.storage.load_db(); db['projects'][0]['tasks'][0].update(status='running', job_id='751321')
        self.storage.save_db(db, backup=False)
        with patch.object(self.jobs.ssh, 'run_remote', return_value={
                'exit_code': 0, 'stdout': 'Job <751321> is being terminated'}), \
             patch.object(self.unknown, 'jobs', side_effect=AssertionError('停止不查询LSF')):
            response = self.jobs.stop_task('t1')
        self.assertFalse(response['data']['stop_pending'])
        task = self.storage.load_db()['projects'][0]['tasks'][0]
        self.assertEqual(task['status'], 'pending')
        self.assertIsNone(task['job_id'])
        self.assertEqual(self.hpc.submit_count(), 0)

    def test_terminal_sync_failure_retries_without_losing_finish_or_double_charging(self):
        record = self.execute()
        with patch.object(self.unknown, 'jobs', return_value=self._terminal_rows(record)), \
             patch.object(self.gateway, 'db_transaction', side_effect=OSError('模拟项目库失败')):
            self.gateway.reconcile(record['id'])
        result = self.ledger.get(record['id'])
        self.assertTrue(result['job_finished'])
        self.assertTrue(result['sync_error'])
        with patch.object(self.unknown, 'jobs') as query:
            self.gateway.reconcile(record['id'])
            query.assert_not_called()
        result = self.ledger.get(record['id'])
        self.assertTrue(result['job_finished'])
        self.assertIsNone(result['sync_error'])
        self.assertEqual(result['consumed_core_hours'], 24)

    def test_task_reconcile_http_is_human_owner_only_and_never_submits(self):
        from mock_hpc import ApplicationClient
        import main
        from config import save_settings
        save_settings({'auto_inspection_enabled': False, 'auto_report_enabled': False})
        owner_token, _ = self.auth.create_session(self.owner)
        other_token, _ = self.auth.create_session(self.other)
        path = '/api/agent-execution/tasks/t1/reconcile'
        with ApplicationClient(main.app) as client:
            record = self.execute()
            self.assertEqual(client.post(path).status_code, 401)
            self.assertEqual(client.post(path, headers={'Authorization':'Bearer '+other_token}).status_code, 403)
            self.assertEqual(client.post(path, headers={'Authorization':'Bearer '+self.token}).status_code, 403)
            self.hpc.set_jobs([[record['job_id'], 'RUN', record['plan']['work_dir'], record['execution_name']]])
            response = client.post(path, headers={'Authorization':'Bearer '+owner_token})
            self.assertTrue(response.json()['data']['blocked'])
            self.hpc.set_jobs([[record['job_id'], 'EXIT', record['plan']['work_dir'], record['execution_name']]])
            response = client.post(path, headers={'Authorization':'Bearer '+owner_token})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertFalse(response.json()['data']['blocked'])
        self.assertEqual(self.hpc.submit_count(), 1)

    def test_stop_preserves_concurrent_scientific_completion_and_clears_intent(self):
        record = self.execute()
        def killed(*args, **kwargs):
            db = self.storage.load_db()
            db['projects'][0]['tasks'][0]['status'] = 'completed'
            self.storage.save_db(db, backup=False)
            return {'exit_code': 0}
        with patch.object(self.jobs.ssh, 'run_remote', side_effect=killed), \
             patch.object(self.unknown, 'jobs', return_value=self._terminal_rows(record)):
            response = self.jobs.stop_task('t1')
        self.assertFalse(response['data']['stop_pending'])
        self.assertEqual(response['data']['new_status'], 'completed')
        task = self.storage.load_db()['projects'][0]['tasks'][0]
        self.assertEqual(task['status'], 'completed')
        self.assertIsNone(task.get('stop_requested_at'))
