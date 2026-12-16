#!/usr/bin/env python
"""Check the IDSs written by a workflow run.

Usage: check_output.py [--reference-dir DIR] [--update] [--rtol RTOL] <config_folder> <ids> [<ids> ...]

Each IDS must be written with at least one time slice. When --reference-dir is given, all numerical
values of the IDS (except ids_properties and code) are also compared with DIR/<ids>.json:
each array must match within RTOL relative to the largest absolute value of its reference, within
BEAM_TRACING_RTOL for the beam-tracing arrays. A beam-tracing array whose number of points differs from its
reference is compared on the points both have, except the last point of the shorter one. The values in NOT_COMPARED are listed, not compared.
With --update, the reference files are (re)written from this run instead.
A NaN or +-Inf value in the output or in the reference is a failure, and no reference is written
from an output that holds one.

To keep the references small enough for the repository, arrays with more than MAX_FULL_SIZE values
(e.g. ray tracing trajectories) are stored as a summary (shape, min, max, mean, rms) instead of in full.

The output entry is read from <config_folder>/input_workflow.xml (input_workflow_reg.xml when HCDWF_TEST_MODE=1
selects it), the same way the workflow opens it.
"""
import argparse
import contextlib
import io
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET

import numpy as np

import imas
from imas import ids_defs

from hcdworkflow.config_files import config_file

SKIPPED = ("ids_properties", "code")
MAX_FULL_SIZE = 100
SUMMARY_KEYS = ("min", "max", "mean", "rms")
TRAJECTORY = re.compile(r"beam_tracing\[\d+\]/beam\[\d+\]/")
BEAM_TRACING_RTOL = 1e-2
# Values that differ between compilers by more than the tolerance
NOT_COMPARED = {
    "distributions": ("distribution[12]/profiles_1d[0]/density_fast", "distribution[12]/profiles_1d[0]/pressure_fast"),
}


def summary(value):
    """Fingerprint of a large array: its shape and a few statistics"""
    return {
        "shape": list(value.shape),
        "min": float(np.min(value)),
        "max": float(np.max(value)),
        "mean": float(np.mean(value)),
        "rms": float(np.sqrt(np.mean(np.square(value, dtype=float)))),
    }


def is_finite(value):
    """True when an array holds no NaN or +-Inf; for a summary {"summary": {...}}, when its min, max, mean
    and rms are finite (an rms overflows to Inf for values above about 1e154)"""
    if isinstance(value, dict):
        value = [value["summary"][key] for key in SUMMARY_KEYS]
    return bool(np.all(np.isfinite(np.asarray(value, dtype=float))))


def report_non_finite(values):
    """Print the paths of the arrays holding NaN or +-Inf values; 1 when there is one, else 0"""
    bad = [path for path in sorted(values) if not is_finite(values[path])]
    for path in bad:
        print(f"    {path}: NaN or Inf in output")
    return 1 if bad else 0


def workflow_parameters(config_folder):
    root = ET.parse(config_file(os.path.join(config_folder, "input_workflow.xml"))).getroot()
    return {child.tag: (child.text or "").strip() for child in root.find("workflow_parameters")}


def open_output(config_folder):
    par = workflow_parameters(config_folder)
    if par["output_user_or_path"].startswith("imas:"):
        print(f"> Checking output {par['output_user_or_path']}")
        return imas.DBEntry(par["output_user_or_path"], "r")
    user_or_path = os.getenv("USER") if par["output_user_or_path"] == "default" else par["output_user_or_path"]
    database = par["input_database"] if par["output_database"] == "default" else par["output_database"]
    backend = getattr(ids_defs, f"{par.get('output_backend', 'MDSPLUS')}_BACKEND")
    shot, run = int(par["shot_nr"]), int(par["run_out"])

    print(f"> Checking output {user_or_path} {database} shot={shot} run={run}")
    entry = imas.DBEntry(backend, database, shot, run, user_or_path)
    entry.open()
    return entry


def numerical_values(ids):
    """All filled numerical leaves of an IDS as {path with indices: list or summary}, e.g. coherent_wave[0]/..."""
    values = {}
    for node in imas.util.tree_iter(ids, leaf_only=True):
        path = str(node.metadata.path)
        if path.startswith(SKIPPED):
            continue
        value = np.asarray(node.value)
        if value.dtype.kind not in "if":
            continue
        # Index of each array of structures in the path, e.g. coherent_wave[0]/global_quantities[3]/power
        path = imas.util.get_full_path(node)
        values[path] = {"summary": summary(value)} if value.size > MAX_FULL_SIZE else value.tolist()
    return values


def compare_summary(path, value, reference, rtol):
    """Compare the summary of a large array, stored as {"summary": {...}}, with its reference"""
    if not (isinstance(value, dict) and isinstance(reference, dict)):
        print(f"    {path}: stored in full in one and as a summary in the other, regenerate the reference")
        return 1
    new, ref = value["summary"], reference["summary"]
    if new["shape"] != ref["shape"]:
        print(f"    {path}: shape {tuple(new['shape'])} differs from reference {tuple(ref['shape'])}")
        return 1
    scale = max(abs(ref["min"]), abs(ref["max"]))
    for key in SUMMARY_KEYS:
        if abs(new[key] - ref[key]) > rtol * scale:
            print(f"    {path}: {key} {new[key]:.6e} differs from reference {ref[key]:.6e} (> {rtol:g} x {scale:.3e})")
            return 1
    return 0


def compare(name, values, reference, rtol):
    failed = 0
    for path in sorted(set(reference) | set(values)):
        if path in NOT_COMPARED.get(name, ()):
            print(f"    {path}: not compared (compiler-sensitive)")
            continue
        tol = BEAM_TRACING_RTOL if TRAJECTORY.search(path) else rtol
        if path not in values:
            print(f"    {path}: MISSING in output")
            failed = 1
            continue
        if path not in reference:
            print(f"    {path}: NOT in reference")
            failed = 1
            continue
        non_finite = [
            label for label, value in (("output", values[path]), ("reference", reference[path])) if not is_finite(value)
        ]
        if non_finite:
            print(f"    {path}: NaN or Inf in {' and '.join(non_finite)}")
            failed = 1
            continue
        if isinstance(reference[path], dict) or isinstance(values[path], dict):
            failed |= compare_summary(path, values[path], reference[path], tol)
            continue
        new, ref = np.asarray(values[path], dtype=float), np.asarray(reference[path], dtype=float)
        if new.shape != ref.shape and TRAJECTORY.search(path) and new.shape[:-1] == ref.shape[:-1]:
            n = min(new.shape[-1], ref.shape[-1]) - 1
            print(f"    {path}: {new.shape[-1]} points, reference {ref.shape[-1]}, first {n} compared")
            new, ref = new[..., :n], ref[..., :n]
        if new.shape != ref.shape:
            print(f"    {path}: shape {new.shape} differs from reference {ref.shape}")
            failed = 1
            continue
        scale = np.max(np.abs(ref)) if ref.size else 0.0
        diff = np.max(np.abs(new - ref)) if ref.size else 0.0
        if diff > tol * scale:
            print(f"    {path}: max difference {diff:.3e} > {tol:g} x {scale:.3e}")
            failed = 1
    print(f"  {name}: values {'DIFFER from' if failed else 'match'} reference ({len(reference)} quantities)")
    return failed


def check_ids(entry, name, args):
    """Check one IDS of the output entry; 1 when the check fails, else 0"""
    try:
        ids = entry.get(name)
        written = ids.ids_properties.homogeneous_time != ids_defs.EMPTY_INT
        n_time = len(ids.time) if written else 0
    except Exception as exc:  # noqa: BLE001 - report any read error as a failed check
        print(f"  {name}: ERROR while reading ({exc})")
        return 1
    if n_time == 0:
        print(f"  {name}: EMPTY")
        return 1
    print(f"  {name}: OK ({n_time} time slices)")

    if not args.reference_dir:
        return 0
    ref_file = os.path.join(args.reference_dir, f"{name}.json")
    values = numerical_values(ids)
    if args.update:
        if report_non_finite(values):
            print(f"  {name}: NaN or Inf in output, reference not written")
            return 1
        os.makedirs(args.reference_dir, exist_ok=True)
        with open(ref_file, "w", encoding="utf-8") as stream:
            json.dump({"dd_version": ids._dd_version, "values": values}, stream, indent=1)
            stream.write("\n")
        print(f"  {name}: reference written to {ref_file} ({len(values)} quantities)")
        return 0
    if not os.path.isfile(ref_file):
        print(f"  {name}: no reference {ref_file}, values not checked")
        return 0
    with open(ref_file, encoding="utf-8") as stream:
        return compare(name, values, json.load(stream)["values"], args.rtol)


def main():
    argp = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    argp.add_argument("config_folder")
    argp.add_argument("ids", nargs="+")
    argp.add_argument("--reference-dir", help="Directory with <ids>.json reference values")
    argp.add_argument("--update", action="store_true", help="Write the reference files from this run")
    argp.add_argument("--rtol", type=float, default=2e-4, help="Relative tolerance (default: %(default)g)")
    argp.add_argument("--results", help="JSON file receiving the result, duration and output of each IDS check")
    args = argp.parse_args()

    try:
        entry = open_output(args.config_folder)
    except Exception as exc:  # noqa: BLE001
        print(f"  ERROR: cannot open output entry ({exc})")
        return 1

    failed, results = 0, {}
    for name in args.ids:
        start, output = time.time(), io.StringIO()
        with contextlib.redirect_stdout(output):
            result = check_ids(entry, name, args)
        print(output.getvalue(), end="")
        results[name] = {"failed": result, "time": time.time() - start, "output": output.getvalue()}
        failed |= result
    entry.close()
    if args.results:
        with open(args.results, "w", encoding="utf-8") as stream:
            json.dump(results, stream, indent=1)
    return failed


if __name__ == "__main__":
    sys.exit(main())
