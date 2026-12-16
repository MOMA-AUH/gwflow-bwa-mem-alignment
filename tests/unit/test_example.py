import os
import runpy
import shutil
import unittest
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from gwflow_bwa_mem_dna_alignment import ReadGroup


EXAMPLE = Path(__file__).resolve().parents[2] / "example"


class ExampleTests(unittest.TestCase):
    def load_groups(self, inputs):
        with TemporaryDirectory() as work, chdir(work):
            shutil.copy(EXAMPLE / "workflow.py", ".")
            shutil.copy(EXAMPLE / "mapping-profile.toml", ".")
            Path("inputs.toml").write_text(inputs)
            with patch.dict(os.environ, ALIGNMENT_SIF="/local/runtime.sif"):
                workflow = runpy.run_path("workflow.py")
            return [pair.read_group for pair in workflow["pairs"]]

    def test_same_lane_on_two_flowcells(self):
        inputs = (EXAMPLE / "inputs.example.toml").read_text()
        self.assertEqual(self.load_groups(inputs), [
            ReadGroup("sample1.lib1.FC101.L001", "lib1", "ILLUMINA", "FC101.L001"),
            ReadGroup("sample1.lib1.FC202.L001", "lib1", "ILLUMINA", "FC202.L001"),
        ])

    def test_explicit_read_group_is_preserved(self):
        inputs = (EXAMPLE / "inputs.example.toml").read_text().split("[pairs.read_group]")[0]
        inputs += """[pairs.read_group]
ID = "original"
LB = "library1"
PL = "ILLUMINA"
PU = "flowcell.lane1"
"""
        self.assertEqual(self.load_groups(inputs), [
            ReadGroup("original", "library1", "ILLUMINA", "flowcell.lane1"),
        ])
