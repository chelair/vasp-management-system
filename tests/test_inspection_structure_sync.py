"""最终结构同步回归；隔离数据目录，所有 SSH 均为 mock。"""
import base64
import copy
from contextlib import nullcontext
import os
import shutil
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

_DATA = tempfile.TemporaryDirectory(prefix="vasp-inspection-test-")
os.environ.setdefault("VASP_WEB_DATA_DIR", _DATA.name)
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

import inspection_runner as runner
import input_state


class FinalStructureSyncTests(unittest.TestCase):
    def setUp(self):
        self.task = {
            "task_id": "t", "task_type": "neb", "status": "running", "job_id": "123",
            "last_analysis_dir": "con4", "last_analysis_bucket": 0,
            "current_output": {"latest_dir": "con4"},
        }
        self.project = {"name": "test", "server": "mock", "tasks": [self.task]}
        self.db = {"projects": [self.project]}
        self.result = {"status": "completed", "neb_band_steps": 23,
                       "current_output": {"latest_dir": "con4"}}

    def apply(self):
        return runner._apply_result(self.db, self.project, self.task, copy.deepcopy(self.result))

    def test_stop_metadata_clears_only_for_the_same_job_with_confirmed_scheduler_terminal(self):
        for job, state, reliable, cleared in (
                ('123','EXIT',True,True),('123','NOT_FOUND',True,True),
                ('123','RUN',True,False),('123','EXIT',False,False),('456','EXIT',True,False)):
            with self.subTest(job=job,state=state,reliable=reliable):
                self.setUp()
                self.task.update(stop_requested_at='2026-11-10T20:45:32',stop_requested_job_id='123')
                self.result.update(scheduler_job_id=job,queue_status=state,scheduler_query_ok=reliable)
                with patch.object(runner,'_sync_neb_image_structures',return_value=([],False)):
                    self.apply()
                self.assertEqual(self.task.get('job_id') is None,cleared)
                self.assertEqual(self.task.get('stop_requested_at') is None,cleared)

    def test_finish_below_25_steps_syncs_once_for_opt_and_neb(self):
        for kind in ("opt", "neb"):
            with self.subTest(kind=kind):
                self.setUp()
                self.task["task_type"] = kind
                self.result["force_history"] = [{}] * 23
                helper = "_sync_neb_image_structures" if kind == "neb" else "_sync_and_convert_structure"
                with patch.object(runner, helper, return_value=(["synced"], True)) as sync:
                    first = self.apply()
                    self.assertTrue(first["structure_synced"])
                    self.assertEqual(self.task["last_structure_completion"]["steps"], 23)
                    self.assertFalse(self.apply()["structure_synced"])
                    sync.assert_called_once()

    def test_failed_final_sync_retries_after_status_already_completed(self):
        for failure in (RuntimeError("SSH failed"), (["conversion failed"], False)):
            with self.subTest(failure=str(failure)):
                self.setUp()
                self.task["last_analysis_bucket"] = 1
                self.result["neb_band_steps"] = 51
                with patch.object(runner, "_sync_neb_image_structures", side_effect=[failure, ([], True)]) as sync:
                    self.assertFalse(self.apply()["structure_synced"])
                    self.assertEqual(self.task["status"], "completed")
                    self.assertIsNone(self.task.get("last_structure_completion"))
                    self.assertEqual(self.task["last_analysis_bucket"], 1)
                    self.assertTrue(self.apply()["structure_synced"])
                    self.assertEqual(sync.call_count, 2)

    def test_historical_completed_and_low_precision_tasks_get_final_sync(self):
        for old, new in (("completed", "completed"), ("running", "low_precision")):
            with self.subTest(old=old, new=new):
                self.setUp()
                self.task["status"] = old
                self.result["status"] = new
                with patch.object(runner, "_sync_neb_image_structures", return_value=([], True)):
                    self.assertTrue(self.apply()["structure_synced"])
                    self.assertEqual(self.task["status"], "completed")
                    self.assertFalse(self.apply()["structure_synced"])

    def test_old_structure_only_completion_marker_gets_file_sync_upgrade(self):
        self.task.update(status="completed", last_structure_completion={"dir":"con4", "job_id":"123", "steps":23})
        with patch.object(runner, "_sync_neb_image_structures", return_value=([], True)) as sync:
            self.assertTrue(self.apply()["structure_synced"])
            self.assertEqual(self.task["last_structure_completion"]["files_version"], 1)
            self.assertFalse(self.apply()["structure_synced"])
            sync.assert_called_once()

    def test_previous_completion_marker_cannot_mask_failed_sync_after_reopen(self):
        self.task["last_structure_completion"] = {"dir": "con4", "job_id": "123", "steps": 23}
        with patch.object(runner, "_sync_neb_image_structures", side_effect=[([], False), ([], True)]):
            self.assertFalse(self.apply()["structure_synced"])
            self.assertIsNone(self.task["last_structure_completion"])
            self.assertTrue(self.apply()["structure_synced"])

    def test_running_throttle_directory_changes_and_retry_are_preserved(self):
        self.result["status"] = "running"
        with patch.object(runner, "_sync_neb_image_structures", return_value=([], True)) as sync:
            self.assertFalse(self.apply()["structure_synced"])
            self.result["neb_band_steps"] = 25
            self.assertTrue(self.apply()["structure_synced"])
            self.result["neb_band_steps"] = 49
            self.assertFalse(self.apply()["structure_synced"])
            self.result["current_output"]["latest_dir"] = "con5"
            self.result["neb_band_steps"] = 1
            sync.return_value = ([], False)
            self.assertFalse(self.apply()["structure_synced"])
            self.assertEqual(self.task["last_analysis_dir"], "con4")
            sync.return_value = ([], True)
            self.assertTrue(self.apply()["structure_synced"])
            self.assertEqual(self.task["last_analysis_dir"], "con5")

    def test_resumed_run_invalidates_final_sync_and_new_output_resyncs(self):
        with patch.object(runner, "_sync_neb_image_structures", return_value=([], True)):
            self.apply()
            self.result["status"] = "running"
            self.apply()
            self.assertIsNone(self.task["last_structure_completion"])
            self.result["status"] = "completed"
            self.assertTrue(self.apply()["structure_synced"])
            self.result["neb_band_steps"] = 24
            self.assertTrue(self.apply()["structure_synced"])
            self.result["job_id"] = "124"
            self.assertTrue(self.apply()["structure_synced"])

    def test_ended_unconverged_or_interrupted_output_syncs_once_below_old_bucket(self):
        for kind in ('opt', 'neb'):
            for state in ('unconverged', 'zombied'):
                with self.subTest(kind=kind, state=state):
                    self.setUp()
                    self.task.update(task_type=kind, status=state, last_analysis_bucket=5)
                    self.result.update(status=state, neb_band_steps=100, force_history=[{}]*100)
                    helper = '_sync_neb_image_structures' if kind == 'neb' else '_sync_and_convert_structure'
                    with patch.object(runner, helper, return_value=([], True)) as sync:
                        self.assertTrue(self.apply()['structure_synced'])
                        self.assertEqual(self.task['status'], state)
                        self.assertEqual(self.task['last_structure_completion']['steps'], 100)
                        self.assertFalse(self.apply()['structure_synced'])
                        sync.assert_called_once()

    def test_unconverged_final_sync_retries_without_changing_status(self):
        self.task.update(status='unconverged', last_analysis_bucket=4)
        self.result.update(status='unconverged', neb_band_steps=100)
        with patch.object(runner, '_sync_neb_image_structures', side_effect=[([], False), ([], True)]) as sync:
            self.assertFalse(self.apply()['structure_synced'])
            self.assertIsNone(self.task.get('last_structure_completion'))
            self.assertTrue(self.apply()['structure_synced'])
            self.assertFalse(self.apply()['structure_synced'])
            self.assertEqual(self.task['status'], 'unconverged')
            self.assertEqual(sync.call_count, 2)

    def test_running_in_same_directory_after_step_reset_resumes_sync_and_throttle(self):
        self.task['last_analysis_bucket'] = 5
        self.result.update(status='running', neb_band_steps=15)
        with patch.object(runner, '_sync_neb_image_structures', return_value=([], True)) as sync:
            self.assertTrue(self.apply()['structure_synced'])
            self.assertEqual(self.task['last_analysis_bucket'], 0)
            self.result['neb_band_steps'] = 24
            self.assertFalse(self.apply()['structure_synced'])
            self.result['neb_band_steps'] = 25
            self.assertTrue(self.apply()['structure_synced'])
            self.assertEqual(sync.call_count, 2)

    def test_electronic_tasks_keep_existing_structure_sync_policy(self):
        for kind in ("ele", "ele_diff"):
            self.task["task_type"] = kind
            with patch.object(runner, "_sync_neb_image_structures") as neb, patch.object(runner, "_sync_and_convert_structure") as opt:
                self.assertFalse(self.apply()["structure_synced"])
                neb.assert_not_called()
                opt.assert_not_called()

    def test_frequency_syncs_first_inspection_and_finish_and_retries_failure(self):
        self.task.update(task_type="frac", last_analysis_bucket=None)
        self.result.update(status="running", force_history=[])
        with patch.object(runner, "_sync_and_convert_structure", side_effect=[([], True), ([], False), ([], True)]) as sync:
            self.assertTrue(self.apply()["structure_synced"])
            self.assertFalse(self.apply()["structure_synced"])
            self.result["status"] = "completed"
            self.assertFalse(self.apply()["structure_synced"])
            self.assertTrue(self.apply()["structure_synced"])
            self.assertFalse(self.apply()["structure_synced"])
            self.assertEqual(sync.call_count, 3)
            self.assertFalse(sync.call_args_list[0].kwargs['include_outputs'])
            self.assertTrue(sync.call_args_list[-1].kwargs['include_outputs'])

    def test_neb_first_inspection_syncs_before_25_steps_then_keeps_throttle(self):
        self.task.pop('last_analysis_bucket')
        self.result.update(status='running', neb_band_steps=1)
        with patch.object(runner, '_sync_neb_image_structures', return_value=([], True)) as sync:
            self.assertTrue(self.apply()['structure_synced'])
            self.result['neb_band_steps'] = 24
            self.assertFalse(self.apply()['structure_synced'])
            self.result['neb_band_steps'] = 25
            self.assertTrue(self.apply()['structure_synced'])
            self.assertEqual(sync.call_count, 2)


class StructureTransferTests(unittest.TestCase):
    def test_neb_missing_image_or_conversion_failure_is_not_success(self):
        payload = base64.b64encode(b"new structure\n").decode()
        for missing, converts in ((False, True), (True, True), (False, False)):
            with self.subTest(missing=missing, converts=converts), tempfile.TemporaryDirectory() as root:
                lines = [part for name in ('INCAR', 'KPOINTS', 'POTCAR') for part in ('@@@FILE:' + name, payload)]
                lines.extend(["@@@EXPECTED:00", "@@@FILE:00/POSCAR", payload, "@@@EXPECTED:01"])
                if not missing:
                    lines.extend(["@@@FILE:01/POSCAR", payload, "@@@FILE:01/CONTCAR", payload])
                remote = {"exit_code": 0, "stdout": "\n".join(lines)}
                with patch.object(runner.ssh, "run_remote", return_value=remote), \
                     patch.object(runner, "task_remote_dir", return_value="/test"), \
                     patch.object(runner, "task_dir", return_value=Path(root)), \
                     patch.object(runner, "local_files_dir", return_value=Path(root) / 'files'), \
                     patch.object(runner, "convert_structure_to_cif", return_value=converts):
                    markers, success = runner._sync_neb_image_structures({"name": "test", "server": "mock"}, {})
                self.assertEqual(success, not missing and converts)
                if not success:
                    self.assertTrue(any("下次巡检重试" in m for m in markers))

    def test_opt_old_local_files_cannot_mask_download_failure(self):
        with tempfile.TemporaryDirectory() as root:
            files = Path(root) / "files"
            files.mkdir()
            for name in ("POSCAR", "CONTCAR"):
                (files / name).write_text("old structure")
            def convert(src, out, **kwargs):
                out.write_text("converted")
                return True
            with patch.object(runner.ssh, "download_file", return_value=False), \
                 patch.object(runner, "local_files_dir", return_value=files), \
                 patch.object(runner, "task_remote_dir", return_value="/test"), \
                 patch.object(runner, "convert_structure_to_cif", side_effect=convert):
                _, success = runner._sync_and_convert_structure({"name": "test", "server": "mock"}, {})
            self.assertFalse(success)


class CalculationMirrorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="vasp-calculation-mirror-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.remote = self.root / "remote with spaces"
        self.files = self.root / "task/files"
        self.project = {"name": "P", "server": "mock"}
        self.task = {"task_id": "t", "task_type": "neb"}
        self.downloads = []
        for mocked in (
            patch.object(runner, "local_files_dir", return_value=self.files),
            patch.object(input_state, "snapshot_dir", return_value=self.files),
            patch.object(runner, "task_dir", return_value=self.files.parent),
            patch.object(runner, "task_remote_dir", return_value=str(self.remote)),
            patch.object(runner.ssh, "run_remote", side_effect=self.run_script),
            patch.object(runner.ssh, "download_file", side_effect=self.download),
            patch.object(runner, "convert_structure_to_cif", side_effect=self.convert),
        ):
            mocked.start()
            self.addCleanup(mocked.stop)

    def put(self, path, text="actual input"):
        target = self.remote / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def run_script(self, server, script, **kwargs):
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=10)
        return {"exit_code": result.returncode, "stdout": result.stdout, "stderr": result.stderr}

    def download(self, server, path, target):
        self.downloads.append(path)
        if not Path(path).is_file() or not Path(path).stat().st_size:
            return False
        shutil.copyfile(path, target)
        return True

    def convert(self, src, target, **kwargs):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(src.read_text())
        return True

    def neb_inputs(self):
        for name in ("INCAR", "KPOINTS", "POTCAR"):
            self.put("con2/" + name)
        for label in ("00", "01", "02"):
            self.put(f"con2/{label}/POSCAR", f"initial {label}")
            self.put(f"con2/{label}/OUTCAR", f"output {label}")
            self.put(f"con2/{label}/OSZICAR", f"iterations {label}")
        self.put("con2/01/CONTCAR", "relaxed 01")
        self.put("con2/result", "summary")

    def test_neb_standard_directories_keep_initial_and_relaxed_structures_and_final_outputs(self):
        self.neb_inputs()
        _, success = runner._sync_neb_image_structures(self.project, self.task, "con2")
        self.assertTrue(success)
        self.assertEqual(self.downloads, [])
        self.assertEqual((self.files / "01/POSCAR").read_text(), "initial 01")
        self.assertEqual((self.files / "01/CONTCAR").read_text(), "relaxed 01")
        self.assertFalse((self.files / "00/CONTCAR").exists())
        self.assertFalse((self.files / "neb_images").exists())
        cifs = self.files.parent / "reports/structure/images"
        self.assertEqual((cifs / "00.cif").read_text(), "initial 00")
        self.assertEqual((cifs / "01.cif").read_text(), "relaxed 01")
        self.assertFalse((self.files / "01/OUTCAR").exists())
        _, success = runner._sync_neb_image_structures(self.project, self.task, "con2", include_outputs=True)
        self.assertTrue(success)
        self.assertEqual(len(self.downloads), 7)
        self.assertEqual((self.files / "01/OUTCAR").read_text(), "output 01")
        self.assertEqual((self.files / "result").read_text(), "summary")

    def test_neb_missing_middle_contcar_does_not_render_initial_as_relaxed(self):
        self.neb_inputs()
        (self.remote / "con2/01/CONTCAR").unlink()
        _, success = runner._sync_neb_image_structures(self.project, self.task, "con2")
        self.assertFalse(success)
        self.assertTrue((self.files / "01/POSCAR").exists())
        self.assertFalse((self.files.parent / "reports/structure/images/01.cif").exists())

    def test_neb_missing_shared_input_does_not_reuse_main_directory_as_current_input(self):
        self.neb_inputs()
        (self.remote / "con2/POTCAR").unlink()
        self.put("POTCAR", "unrelated old potential")
        markers, success = runner._sync_neb_image_structures(self.project, self.task, "con2")
        self.assertFalse(success)
        self.assertFalse((self.files / "POTCAR").exists())
        self.assertTrue(any("POTCAR" in marker for marker in markers))

    def test_frequency_syncs_potcar_and_final_outputs_without_inventing_contcar(self):
        self.task["task_type"] = "frac"
        for name in ("INCAR", "KPOINTS", "POTCAR", "POSCAR", "OUTCAR", "OSZICAR"):
            self.put(name, name + " frequency")
        _, success = runner._sync_and_convert_structure(self.project, self.task, include_outputs=True)
        self.assertTrue(success)
        self.assertEqual((self.files / "POTCAR").read_text(), "POTCAR frequency")
        self.assertEqual((self.files / "OUTCAR").read_text(), "OUTCAR frequency")
        self.assertTrue((self.files / "POSCAR.cif").exists())
        self.assertFalse((self.files / "CONTCAR").exists())

    def test_failed_output_download_preserves_previous_complete_mirror_and_retries(self):
        self.neb_inputs()
        target = self.files / "01/OUTCAR"
        target.parent.mkdir(parents=True)
        target.write_text("previous complete output")
        original = self.download
        def failed(server, path, destination):
            if path.endswith("01/OUTCAR"):
                Path(destination).write_text("partial download")
                return False
            return original(server, path, destination)
        with patch.object(runner.ssh, "download_file", side_effect=failed):
            _, success = runner._sync_neb_image_structures(self.project, self.task, "con2", include_outputs=True)
        self.assertFalse(success)
        self.assertEqual(target.read_text(), "previous complete output")
        self.assertFalse(list(self.files.rglob("*.tmp")))
        self.assertTrue(runner._sync_neb_image_structures(self.project, self.task, "con2", include_outputs=True)[1])

    def test_inspection_refreshes_remote_metadata_but_preserves_local_drafts(self):
        self.task.update(task_type="frac", status="running", job_id="123", input_state={
            "draft":{"INCAR":{"ENCUT":"600"}}, "changes":[{"file":"INCAR", "key":"ENCUT", "to":"600"}]})
        self.project['tasks'] = [self.task]
        for name in ("KPOINTS", "POTCAR", "POSCAR", "OUTCAR", "OSZICAR"):
            self.put(name, name + " current")
        self.put("INCAR", "ENCUT=500\nIBRION=5\nSIGMA=0.05")
        self.files.mkdir(parents=True)
        (self.files / 'INCAR').write_text('ENCUT=600')
        result = runner._apply_result({'projects':[self.project]}, self.project, self.task,
                                      {'status':'completed', 'force_history':[{}]})
        self.assertTrue(result['structure_synced'])
        self.assertEqual((self.files / 'INCAR').read_text(), 'ENCUT=600')
        state = self.task['input_state']
        self.assertEqual(state['files']['INCAR']['params']['ENCUT'], '500')
        self.assertTrue(state['files']['INCAR']['protected'])
        self.assertEqual(state['draft']['INCAR']['ENCUT'], '600')
        self.assertEqual(state['source']['kind'], 'inspection')
        self.assertIn('POTCAR', state['files'])


class InspectionExecutionRaceTests(unittest.TestCase):
    setUp = FinalStructureSyncTests.setUp

    def _late_batch(self, expected):
        self.result['task_id'] = 't'
        with patch.object(runner, 'db_transaction', return_value=nullcontext(self.db)), \
             patch.object(runner, 'archive_results', return_value='mock-archive') as archive, \
             patch.object(runner, '_apply_result') as apply, \
             patch('structure_images.schedule_for_project_tasks'):
            rows, _ = runner._apply_batch('mock', 'test', ['t'], [self.result], 'test', expected_tasks={'t': expected})
            apply.assert_not_called()
            self.assertTrue(rows[0]['rejected'])
            self.assertFalse(rows[0]['structure_synced'])
            self.assertEqual(archive.call_args.args[0], [])

    def test_late_inspection_cannot_restore_stopped_job(self):
        expected = runner._execution_snapshot(self.task)
        self.task.update(status='pending', job_id=None, stop_requested_at='stop')
        self._late_batch(expected)
        self.assertIsNone(self.task['job_id'])
        self.assertEqual(self.task['status'], 'pending')

    def test_late_inspection_cannot_overwrite_new_submission(self):
        expected = runner._execution_snapshot(self.task)
        self.task['job_id'] = '456'
        self._late_batch(expected)
        self.assertEqual(self.task['job_id'], '456')

    def test_late_inspection_cannot_overwrite_changed_directory_or_archived_task(self):
        for changes in ({'remote_dir': 'new/con5'}, {'status': 'archived'}, {'stop_requested_job_id': '123'}):
            with self.subTest(changes=changes):
                self.setUp()
                expected = runner._execution_snapshot(self.task)
                self.task.update(changes)
                self._late_batch(expected)

    def test_same_execution_snapshot_preserves_normal_inspection_apply_and_archive(self):
        expected = runner._execution_snapshot(self.task)
        self.result['task_id'] = 't'
        row = {'task_id': 't', 'project': 'test', 'new_status': 'completed', 'old_status': 'running',
               'observed_changed': True, 'structure_synced': True, 'notes': [], 'markers': []}
        with patch.object(runner, 'db_transaction', return_value=nullcontext(self.db)), \
             patch.object(runner, 'archive_results', return_value='mock-archive') as archive, \
             patch.object(runner, '_apply_result', return_value=row) as apply, \
             patch('structure_images.schedule_for_project_tasks'):
            runner._apply_batch('mock', 'test', ['t'], [self.result], 'test', expected_tasks={'t': expected})
            apply.assert_called_once()
            self.assertEqual(len(archive.call_args.args[0]), 1)
            self.assertTrue(archive.call_args.args[0][0]['analysis_needed'])


if __name__ == "__main__":
    unittest.main()
