"""Project ZIP layout and authenticated downloads, using temporary local data only."""

import io
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from urllib.parse import urlencode
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
_TEMP = tempfile.TemporaryDirectory(prefix="vasp-export-test-")
os.environ["VASP_WEB_DATA_DIR"] = str(Path(_TEMP.name) / "data")
os.environ["VASP_AI_KEY_FILE"] = str(Path(_TEMP.name) / "ai.key")

import config
if config.DATA_DIR != Path(os.environ["VASP_WEB_DATA_DIR"]):
    raise unittest.SkipTest("Run tests/test_project_export.py in its own process")

import auth
import permissions
import project_export as export
import report_store as reports
import storage
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from middleware.auth import install
from routers.projects import router
from routers.project_reports import router as report_router
import uvicorn


class ProjectExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        config.ensure_data_dirs()
        cls.alice, _ = auth.create_user("alice", "MockPassword123!", role="user")
        cls.bob, _ = auth.create_user("bob", "MockPassword123!", role="user")
        cls.token, _ = auth.create_session(cls.alice)
        cls.bob_token, _ = auth.create_session(cls.bob)
        app = FastAPI()
        app.include_router(router, prefix="/api")
        app.include_router(report_router, prefix="/api")
        install(app)

        @app.exception_handler(permissions.PermissionDenied)
        async def denied(request, exc):
            return JSONResponse(status_code=403, content={"success": False, "message": exc.message})

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        cls.base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        cls.server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
        cls.thread = threading.Thread(target=cls.server.run, kwargs={"sockets": [sock]}, daemon=True)
        cls.thread.start()
        deadline = time.monotonic() + 10
        while not cls.server.started:
            if time.monotonic() > deadline:
                raise RuntimeError("Test server did not start")
            time.sleep(0.02)

    @classmethod
    def tearDownClass(cls):
        cls.server.should_exit = True
        cls.thread.join(5)
        _TEMP.cleanup()

    def setUp(self):
        self.name = self._testMethodName
        self.root = config.PROJECTS_DIR / self.name
        self.project = {"name": self.name, "project_id": self.name, "owner": "alice", "tasks": []}
        self.ssh = patch("ssh.run_remote", side_effect=AssertionError("Export must not contact HPC"))
        self.ssh.start()
        self.addCleanup(self.ssh.stop)

    def task(self, path, kind="opt"):
        self.project["tasks"].append({"dir_path": f"{self.name}/{path}", "task_type": kind})

    def put(self, path, content="original\n"):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
        return target

    def saved_report(self, project=None):
        project = project or self.project
        rid = "rpt_" + project["project_id"]
        document = {"schema_version":"1.2.0", "metadata":{"report_id":rid,
                    "project_id":project['project_id'], "project_name":project['name'], "generated_at":"2026-12-04T12:00:00"},
                    "markdown_sections":[{"key":"science", "title":"科学结果", "markdown":"已保存正文\n\n![曲线](charts/plot.svg)\n\n![结构](images/structure.png)"},
                                         {"key":"risks", "title":"风险", "markdown":"隐藏章节的标记"}]}
        reports.save_report(document, "已保存正文", {"plot.svg":'<svg xmlns="http://www.w3.org/2000/svg"><text>冻结曲线</text></svg>'})
        directory = reports.report_dir(rid)
        (directory / 'images/structure.png').write_bytes(b'isolated-image')
        reports.save_edits(rid, ['risks'], [])
        from report_layout import Layout, LayoutObject
        reports.save_layout(rid, Layout(objects=[LayoutObject(id='delivery-note', report_id=rid, region='science',
            kind='text', x=40, y=40, width=160, height=80, text='已保存排版批注')]).model_dump())
        return rid

    def test_selected_report_uses_saved_export_with_hidden_layout_and_offline_assets(self):
        rid = self.saved_report()
        before = {p: p.read_bytes() for p in reports.REPORTS_DIR.rglob('*') if p.is_file()}
        self.assertEqual(export.preview(self.project)['file_count'], 0)
        view = export.preview(self.project, rid)
        name = f"结果文件/{self.name}_项目报告_2026-12-04.html"
        self.assertEqual(view['paths'], [name])
        self.assertEqual(view['result_count'], 1)
        archive = export.build_archive(self.project, rid)
        self.addCleanup(archive.unlink, missing_ok=True)
        with zipfile.ZipFile(archive) as output:
            html = output.read(name).decode()
        self.assertIn('已保存正文', html)
        self.assertIn('冻结曲线', html)
        self.assertIn('data:image/png;base64,', html)
        self.assertIn('已保存排版批注', html)
        self.assertNotIn('隐藏章节的标记', html)
        self.assertEqual(html, reports.render_saved_html(rid)[1])
        self.assertEqual(before, {p: p.read_bytes() for p in reports.REPORTS_DIR.rglob('*') if p.is_file()})

    def test_report_selection_is_project_scoped_and_missing_selection_fails(self):
        foreign = {'project_id':'foreign-report-project', 'name':'ForeignProject'}
        rid = self.saved_report(foreign)
        with patch.object(reports, 'render_saved_html', side_effect=AssertionError('Must authorize report before render')):
            for selected in (rid, 'missing-report', '../../other-report'):
                with self.assertRaisesRegex(ValueError, '不属于当前项目'):
                    export.preview(self.project, selected)
        rid = self.saved_report()
        path = reports.report_dir(rid) / 'report.json'
        doc = json.loads(path.read_text())
        doc['metadata']['project_id'] = 'foreign-report-project'
        path.write_text(json.dumps(doc))
        with self.assertRaisesRegex(ValueError, '不匹配'):
            export.build_archive(self.project, rid)

    def test_authenticated_report_preview_zip_and_normal_html_export_share_current_render(self):
        rid = self.saved_report()
        storage.save_db({'projects':[self.project]}, backup=False)
        prefix = self.base + f'/api/projects/{self.name}'
        for token, status in ((None,401),(self.bob_token,403)):
            headers = {'Authorization':'Bearer '+token} if token else {}
            with patch.object(export, 'report_file', side_effect=AssertionError('Unauthorized report render')):
                for route in ('/files/preview', '/files.zip'):
                    with self.assertRaises(HTTPError) as error:
                        urlopen(Request(prefix + route + '?report_id=' + rid, headers=headers))
                    self.assertEqual(error.exception.code,status)
                    error.exception.close()
        headers = {'Cookie':'vasp_token='+self.token}
        with urlopen(Request(prefix+'/files/preview?report_id='+rid, headers=headers)) as response:
            preview = json.load(response)['data']
        with urlopen(Request(prefix+'/files.zip?report_id='+rid, headers=headers)) as response:
            with zipfile.ZipFile(io.BytesIO(response.read())) as output:
                bundled = output.read(preview['paths'][0])
        with urlopen(Request(self.base+'/api/reports/project/'+rid+'/export.html',headers=headers)) as response:
            self.assertEqual(bundled,response.read())
        for route in ('/files/preview', '/files.zip'):
            with self.assertRaises(HTTPError) as error:
                urlopen(Request(prefix+route+'?report_id=missing-report',headers=headers))
            self.assertEqual(error.exception.code,400)
            error.exception.close()

    def test_layout_preserves_calculations_and_analysis_without_internal_wrappers(self):
        self.task("opt/model1")
        self.task("opt/model1/con2")
        self.task("ele/model2", "ele")
        self.task("ele/model2/diffcharge_files/1", "ele_diff")
        self.task("free_energy/PATH/1")
        self.task("free_energy/PATH/1/frac", "frac")
        self.task("neb/PATH/opt/IS")
        self.task("neb/PATH/opt/FS")
        self.task("neb/PATH/neb", "neb")
        for path in ["opt/model1", "ele/model2", "free_energy/PATH/1", "free_energy/PATH/1/frac",
                     "neb/PATH/opt/IS", "neb/PATH/opt/FS", "neb/PATH/neb"]:
            self.put(f"{path}/files/INCAR")
        self.put("opt/model1/INCAR", "old template")
        self.put("opt/model1/files/OUTCAR", "raw output\n")
        self.put("opt/model1/files/vasp.lsf")
        self.put("opt/model1/files/old_POSCAR")
        self.put("opt/model1/files/POSCAR.cif")
        self.put("opt/model1/continuation/con2/OUTCAR")
        self.put("opt/model1/reports/outcar_tail.txt")
        self.put("neb/PATH/neb/files/00/POSCAR")
        self.put("neb/PATH/neb/files/01/OUTCAR")
        self.put("neb/PATH/neb/files/01/CONTCAR", "latest geometry")
        self.put("neb/PATH/neb/files/neb_images/01/CONTCAR", "old geometry")
        self.put("ele/model2/files/LOCPOT")
        self.put("ele/model2/files/CHGCAR")
        self.put("ele/model2/diffcharge_files/1/OUTCAR")
        self.put("ele/model2/diffcharge_files/2/files/OUTCAR")
        self.put("ele/model2/diffcharge_files/chgfiles/CHGCAR_diff.vasp", "derived charge")
        self.put("ele/model2/diffcharge_files/images/chgdiff_a.png")
        self.put("ele/model2/bader/ACF.dat")
        self.put("ele/model2/bader/CONTCAR")
        self.put("ele/model2/bader/meta.json", json.dumps({"zval": {"O": 6}, "result": {"charge": 1}, "run_id": "internal"}))
        self.put("ele/model2/pdos/dos.json", '{"metadata":{"efermi":1}}')
        self.put("ele/model2/pdos/meta.json", '{"run_id":"internal"}')
        self.put("ele/model2/workfunction/PLANAR_AVERAGE.dat")
        self.put("ele/model2/workfunction/meta.json", '{"result":{"work_function_ev":4.2},"status":"done"}')
        self.put("ele/model2/images/.view_version")
        self.put("ele/model2/images/contcar_a.png")
        self.put("ele/model2/reports/structure/CONTCAR.cif")
        self.put("neb/PATH/neb/reports/structure/images/01.cif")
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        archive = export.build_archive(self.project)
        self.addCleanup(archive.unlink, missing_ok=True)
        with zipfile.ZipFile(archive) as z:
            names = z.namelist()
            self.assertEqual(len(names), len(set(names)))
            self.assertTrue(all(not name.endswith("/") for name in names))
            self.assertTrue(all(not any(part in {"files", "neb_images", "continuation", "reports"} for part in name.split("/")) for name in names))
            self.assertEqual(z.read("计算文件/opt/model1/INCAR"), b"original\n")
            self.assertEqual(z.read("计算文件/opt/model1/OUTCAR"), b"raw output\n")
            self.assertEqual(z.read("计算文件/neb/PATH/neb/01/CONTCAR"), b"latest geometry")
            self.assertIn("结果文件/neb/PATH/neb/images/01.cif", names)
            self.assertIn("结构文件/opt/model1/POSCAR.cif", names)
            self.assertIn("结构文件/ele/model2/CONTCAR.cif", names)
            self.assertIn("结构文件/neb/PATH/neb/01.cif", names)
            self.assertFalse(any("/images/images/" in name for name in names))
            for path in ["free_energy/PATH/1/INCAR", "free_energy/PATH/1/frac/INCAR", "neb/PATH/opt/IS/INCAR",
                         "neb/PATH/opt/FS/INCAR", "neb/PATH/neb/00/POSCAR", "neb/PATH/neb/01/OUTCAR",
                         "ele/model2/diffcharge_files/1/OUTCAR", "ele/model2/diffcharge_files/2/OUTCAR",
                         "ele/model2/CHGCAR", "ele/model2/LOCPOT"]:
                self.assertIn("计算文件/" + path, names)
            for path in ["bader/ACF.dat", "bader/CONTCAR", "pdos/dos.json", "workfunction/PLANAR_AVERAGE.dat",
                         "diffcharge/CHGCAR_diff.vasp", "images/chgdiff_a.png", "images/contcar_a.png", "images/CONTCAR.cif"]:
                self.assertIn("结果文件/ele/model2/" + path, names)
            scientific = json.loads(z.read("结果文件/ele/model2/bader/summary.json"))
            self.assertEqual(scientific, {"zval": {"O": 6}, "result": {"charge": 1}})
            self.assertNotIn("status", json.loads(z.read("结果文件/ele/model2/workfunction/summary.json")))
            self.assertFalse(any("meta.json" in name or "vasp.lsf" in name or "old_POSCAR" in name or ".view_version" in name for name in names))
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})

    def test_symlinks_and_cross_project_task_paths_are_not_exported(self):
        self.task("opt/M")
        outside = Path(_TEMP.name) / "private"
        outside.mkdir(exist_ok=True)
        (outside / "OUTCAR").write_text("private")
        self.put("opt/M/files/INCAR")
        (self.root / "opt/M/files/OUTCAR").symlink_to(outside / "OUTCAR")
        (self.root / "opt/M/files/POSCAR.cif").symlink_to(outside / "OUTCAR")
        (self.root / "opt/M/bader").symlink_to(outside, target_is_directory=True)
        files, warnings = export.collect(self.project)
        self.assertEqual([f.name for f in files], ["计算文件/opt/M/INCAR"])
        self.assertTrue(warnings)
        self.task("../other/opt/M")
        with self.assertRaises(ValueError):
            export.collect(self.project)

    def test_structure_directory_contains_only_existing_cif_and_supports_structure_only_projects(self):
        self.task("opt/M")
        self.task("neb/PATH/neb", "neb")
        self.task("ele/M", "ele")
        self.task("ele/M/diffcharge_files/1", "ele_diff")
        self.put("opt/M/files/POSCAR.cif", "older CIF")
        self.put("opt/M/reports/structure/POSCAR.cif", "current CIF")
        self.put("opt/M/files/CONTCAR.CIF", "optimized CIF")
        self.put("opt/M/files/.hidden.cif")
        self.put("opt/M/continuation/con1/POSCAR.cif")
        self.put("neb/PATH/neb/files/neb_images/01/CONTCAR.cif")
        self.put("neb/PATH/neb/reports/structure/images/00.cif")
        self.put("ele/M/diffcharge_files/1/POSCAR.cif")
        self.put("ele/M/bader/structure.cif")
        self.put("ele/M/bader/CONTCAR")
        files, _ = export.collect(self.project)
        structures = [item.name for item in files if item.name.startswith("结构文件/")]
        self.assertEqual(set(structures), {
            "结构文件/opt/M/POSCAR.cif", "结构文件/opt/M/CONTCAR.CIF",
            "结构文件/neb/PATH/neb/01/CONTCAR.cif", "结构文件/neb/PATH/neb/00.cif",
            "结构文件/ele/M/diffcharge_files/1/POSCAR.cif", "结构文件/ele/M/bader/structure.cif",
        })
        view = export.preview(self.project)
        self.assertEqual(view["structure_count"], 6)
        self.assertEqual(view["file_count"], view["calculation_count"] + view["result_count"] + view["structure_count"])
        archive = export.build_archive(self.project)
        self.addCleanup(archive.unlink, missing_ok=True)
        with zipfile.ZipFile(archive) as z:
            self.assertEqual(z.read("结构文件/opt/M/POSCAR.cif"), b"current CIF")
        only = {**self.project, "tasks": self.project["tasks"][:1]}
        view = export.preview(only)
        self.assertEqual(view["calculation_count"], 0)
        self.assertEqual(view["structure_count"], 2)
        archive = export.build_archive(only)
        self.addCleanup(archive.unlink, missing_ok=True)
        with zipfile.ZipFile(archive) as z:
            self.assertTrue(any(name.startswith("结构文件/") for name in z.namelist()))

    def test_empty_and_missing_data_never_produce_an_empty_archive(self):
        self.task("opt/missing")
        view = export.preview(self.project)
        self.assertEqual(view["file_count"], 0)
        self.assertTrue(view["warnings"])
        with self.assertRaisesRegex(ValueError, "没有可提取"):
            export.build_archive(self.project)

    def test_authenticated_http_download_and_cleanup(self):
        self.task("opt/M")
        self.put("opt/M/files/OUTCAR", "raw output")
        self.put("opt/M/files/POSCAR.cif", "CIF structure")
        storage.save_db({"projects": [self.project]}, backup=False)
        prefix = self.base + f"/api/projects/{self.name}"
        for token, expected in [(None, 401), (self.bob_token, 403)]:
            headers = {"Authorization": "Bearer " + token} if token else {}
            with patch.object(export, "collect", side_effect=AssertionError("Unauthorized read")):
                for path in ("/files/preview", "/files.zip"):
                    with self.assertRaises(HTTPError) as error:
                        urlopen(Request(prefix + path, headers=headers))
                    self.assertEqual(error.exception.code, expected)
                    error.exception.close()
        headers = {"Cookie": "vasp_token=" + self.token}
        with urlopen(Request(prefix + "/files/preview", headers=headers)) as response:
            preview = json.load(response)["data"]
            self.assertEqual(preview["file_count"], 2)
            self.assertEqual(preview["structure_count"], 1)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
        existing = set(Path(tempfile.gettempdir()).glob("vasp-export-*.zip"))
        with urlopen(Request(prefix + "/files.zip", headers=headers)) as response:
            self.assertEqual(response.headers["Content-Type"], "application/zip")
            self.assertIn("attachment;", response.headers["Content-Disposition"])
            with zipfile.ZipFile(io.BytesIO(response.read())) as z:
                self.assertEqual(z.read("计算文件/opt/M/OUTCAR"), b"raw output")
                self.assertEqual(z.read("结构文件/opt/M/POSCAR.cif"), b"CIF structure")
        for _ in range(100):
            if set(Path(tempfile.gettempdir()).glob("vasp-export-*.zip")) == existing:
                break
            time.sleep(0.01)
        self.assertEqual(set(Path(tempfile.gettempdir()).glob("vasp-export-*.zip")), existing)

    def test_exclusion_preview_and_zip_agree_and_restoration_is_complete(self):
        self.task("opt/M")
        self.task("opt/M2")
        self.put("opt/M/files/OUTCAR", "M output")
        self.put("opt/M2/files/OUTCAR", "M2 output")
        self.put("opt/M/files/INCAR", "input")
        self.put("opt/M/pdos/DOS.dat", "processed")
        self.put("opt/M/files/POSCAR.cif", "structure")
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        excluded = ["计算文件/opt/M/", "结果文件"]
        view = export.preview(self.project, exclude_paths=excluded)
        self.assertEqual(view["excluded_count"], 3)
        self.assertEqual(view["paths"], ["结构文件/opt/M/POSCAR.cif", "计算文件/opt/M2/OUTCAR"])
        self.assertEqual(len(view["available_paths"]), 5)
        archive = export.build_archive(self.project, exclude_paths=excluded)
        self.addCleanup(archive.unlink, missing_ok=True)
        with zipfile.ZipFile(archive) as output:
            self.assertEqual(output.namelist(), view["paths"])
            self.assertEqual(output.read("计算文件/opt/M2/OUTCAR"), b"M2 output")
        single = export.preview(self.project, exclude_paths=["计算文件/opt/M/INCAR"])
        self.assertEqual(single["excluded_count"], 1)
        self.assertIn("计算文件/opt/M/OUTCAR", single["paths"])
        self.assertEqual(export.preview(self.project)["file_count"], 5)
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()})
        with self.assertRaisesRegex(ValueError, "排除后"):
            export.build_archive(self.project, exclude_paths=["计算文件", "结果文件", "结构文件"])
        for path in ("../other", "/结果文件", "计算文件/../结果文件", "计算文件\\opt", ""):
            with self.assertRaises(ValueError):
                export.preview(self.project, exclude_paths=[path])

    def test_http_exclusions_filter_download_including_selected_report(self):
        self.task("opt/M")
        self.put("opt/M/files/OUTCAR", "raw")
        rid = self.saved_report()
        storage.save_db({"projects": [self.project]}, backup=False)
        prefix = self.base + f"/api/projects/{self.name}"
        headers = {"Cookie": "vasp_token=" + self.token}
        query = "?" + urlencode([("report_id", rid), ("exclude_paths", "结果文件")])
        with urlopen(Request(prefix + "/files/preview" + query, headers=headers)) as response:
            view = json.load(response)["data"]
            self.assertEqual(view["excluded_count"], 1)
            self.assertEqual(view["paths"], ["计算文件/opt/M/OUTCAR"])
        with urlopen(Request(prefix + "/files.zip" + query, headers=headers)) as response:
            with zipfile.ZipFile(io.BytesIO(response.read())) as output:
                self.assertEqual(output.namelist(), view["paths"])
        for path in ("/files/preview", "/files.zip"):
            with self.assertRaises(HTTPError) as error:
                urlopen(Request(prefix + path + "?" + urlencode({"exclude_paths": "../other"}), headers=headers))
            self.assertEqual(error.exception.code, 400)
            error.exception.close()

    def test_changed_file_aborts_archive_and_removes_temporary_zip(self):
        self.task("opt/M")
        source = self.put("opt/M/files/OUTCAR", "before")
        files, warnings = export.collect(self.project)
        source.write_text("changed size")
        existing = set(Path(tempfile.gettempdir()).glob("vasp-export-*.zip"))
        with patch.object(export, "collect", return_value=(files, warnings)):
            with self.assertRaisesRegex(ValueError, "文件发生变化"):
                export.build_archive(self.project)
        self.assertEqual(set(Path(tempfile.gettempdir()).glob("vasp-export-*.zip")), existing)


if __name__ == "__main__":
    unittest.main()
