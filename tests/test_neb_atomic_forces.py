"""NEB 逐原子矢量：解析同一步投影、弹簧/爬山力，保留 OPT 和端点口径。"""
import math
import os
from pathlib import Path
import sys
import tempfile
import unittest

_DATA = tempfile.TemporaryDirectory(prefix="vasp-neb-force-test-")
os.environ.setdefault("VASP_WEB_DATA_DIR", _DATA.name)
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
import atomic_forces as af

STRUCTURE = "H\n1\n5 0 0\n0 5 0\n0 0 5\nH\n2\nDirect\n0 0 0\n0 0 0\n"


def step(climb=False):
    maximum = 5 if climb else math.hypot(.2, 4)
    return (
        "POSITION TOTAL-FORCE (eV/Angst)\n-----\n"
        "0 0 0 3 4 0\n0 0 0 0 0 0\n-----\n"
        "free energy TOTEN = -1 eV\n"
        "NEB: Tangent\n-----\n1 0 0\n0 0 0\n\n"
        "NEB: forces: par spring, perp REAL, dneb .2 4 0\n"
        "NEB: projections on to tangent (spring, REAL) .2 3\n"
        f"FORCES: max atom, RMS {maximum:.6f} {maximum / math.sqrt(2):.6f}\n"
    )


def payload(text, task_type="neb", endpoint=False, structure=STRUCTURE):
    return af._build_payload(
        task_id="test", task_type=task_type, image="01", work_dir="/test/01",
        probe={"tail": text, "contcar": structure, "size": len(text), "mtime": 0,
               "neb_endpoint": endpoint}, thresholds=af.DEFAULT_THRESHOLDS,
    )[0]


class NebAtomicForceTests(unittest.TestCase):
    def test_spring_projection_and_climbing_vectors(self):
        for climb in (False, True):
            with self.subTest(climb=climb):
                p = payload(step(climb))
                atom = p["atoms"][0]
                self.assertEqual(atom["fx"], -3 if climb else .2)
                self.assertEqual(atom["fy"], 4)
                self.assertEqual(atom["fz"], 0)
                self.assertEqual(p["force_kind"], "neb_climbing" if climb else "neb")
                self.assertEqual(p["force_max"], atom["fmax"])
                self.assertAlmostEqual(p["force_rms"], atom["fmax"] / math.sqrt(2), delta=1e-6)

    def test_opt_frac_and_neb_endpoints_still_use_raw_vectors_and_component_rms(self):
        for kind, endpoint in (("opt", False), ("frac", False), ("neb", True)):
            with self.subTest(kind=kind):
                p = payload(step(), kind, endpoint)
                self.assertEqual(p["atoms"][0]["fx"], 3)
                self.assertEqual(p["force_max"], 5)
                self.assertAlmostEqual(p["force_rms"], 5 / math.sqrt(6), places=6)
                if kind == "neb":
                    self.assertEqual(p["force_kind"], "raw_endpoint")
                else:
                    self.assertNotIn("force_kind", p)

    def test_fixed_atom_does_not_reenter_neb_statistics(self):
        structure = STRUCTURE.replace("Direct\n0 0 0\n0 0 0", "Selective dynamics\nDirect\n0 0 0 T T T\n0 0 0 F F F")
        p = payload(step().replace("0 0 0 0 0 0", "0 0 0 99 99 99"), structure=structure)
        self.assertEqual(p["atoms"][1]["fmax"], 0)
        self.assertTrue(p["atoms"][1]["fixed"])
        self.assertEqual(p["force_max"], 4.004997)

    def test_incomplete_new_step_does_not_reuse_previous_projection(self):
        for suffix in (
            "POSITION TOTAL-FORCE (eV/Angst)\n-----\n0 0 0 3 4 0\n0 0 0 0 0 0\n-----\n",
            step().split("FORCES: max atom")[0],
        ):
            with self.subTest(suffix=suffix):
                with self.assertRaises(af.NebForceError):
                    payload(step() + suffix)

    def test_inconsistent_or_unsupported_output_does_not_fall_back_to_raw(self):
        for text in (
            step().replace("4.004997 2.831960", "99 99"),
            step().replace("1 0 0\n0 0 0", "1 0 0"),
            step().replace(".2 4 0", ".2 4 .5"),
            step() + "NEBCELL: force vector\n",
        ):
            with self.subTest(text=text):
                with self.assertRaises(af.NebForceError):
                    payload(text)

    def test_ambiguous_force_direction_is_not_guessed_from_scalar_norms(self):
        # 普通力 (+3,4,0) 和爬山力 (-3,4,0) 有相同 max/RMS。
        with self.assertRaisesRegex(af.NebForceError, "无法区分"):
            payload(step(True).replace("(spring, REAL) .2 3", "(spring, REAL) 3 3"))


if __name__ == "__main__":
    unittest.main()
