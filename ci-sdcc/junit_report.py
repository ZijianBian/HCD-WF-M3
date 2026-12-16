#!/usr/bin/env python3
"""Write the JUnit XML report of ci-sdcc/st03-regression.sh.

Usage: junit_report.py <results_dir> <output.xml> <exit status of st03>

One <testsuite> per case folder of <results_dir> holding a steps.tsv file (lines: step, exit status, start and
end time in s since the epoch, log file), one <testcase> per step. The output check gives one <testcase> per IDS
from the check_output.json next to its log, and one skipped <testcase> listing the values not compared.
"""

import datetime
import json
import os
import re
import socket
import subprocess
import sys
import xml.etree.ElementTree as ET

TAIL = 50


def clean(text):
    """Text without the control characters that XML 1.0 does not allow"""
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)


def tail(path, lines=TAIL):
    try:
        with open(path, errors="replace") as stream:
            return "".join(stream.readlines()[-lines:])
    except OSError:
        return ""


def first_errors(text, default):
    errors = [line.strip() for line in text.splitlines() if re.search(r"error|fail|differ|missing|nan", line, re.I)]
    return clean(" | ".join(errors[:5]) or default)[:1000]


def git_commit():
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return os.getenv("bamboo_planRepository_revision", "unknown")


def add_testcase(suite, name, seconds, failed, message, output, skipped=None):
    """Append a <testcase> to suite and count it in the suite's tests, failures and skipped attributes"""
    case = ET.SubElement(suite, "testcase", classname=suite.get("name"), name=name, time=f"{seconds:.3f}")
    if failed:
        ET.SubElement(case, "failure", message=message).text = clean(output)
    if skipped:
        ET.SubElement(case, "skipped", message=skipped)
    ET.SubElement(case, "system-out").text = clean(output)
    for key, add in (("tests", 1), ("failures", bool(failed)), ("skipped", bool(skipped))):
        suite.set(key, str(int(suite.get(key)) + add))


def new_suite(root, name, timestamp):
    attributes = {"name": name, "timestamp": timestamp, "hostname": socket.gethostname(), "errors": "0", "time": "0"}
    return ET.SubElement(root, "testsuite", attributes, tests="0", failures="0", skipped="0")


def read_steps(results_dir, case):
    with open(os.path.join(results_dir, case, "steps.tsv")) as stream:
        return [
            (name, int(status), float(start), float(end), log)
            for name, status, start, end, log in (line.rstrip("\n").split("\t") for line in stream)
        ]


def case_suite(root, case, steps, combo, properties):
    timestamp = datetime.datetime.fromtimestamp(steps[0][2]).isoformat(timespec="seconds")
    suite = new_suite(root, f"{combo}.{case}", timestamp)
    props = ET.SubElement(suite, "properties")
    reference = os.path.join("tests", "reference", case, f"dd-{properties['IMAS_VERSION']}")
    for key, value in {**properties, "reference dir": reference}.items():
        ET.SubElement(props, "property", name=key, value=clean(value))
    for name, status, start, end, log in steps:
        results_file = os.path.join(os.path.dirname(log), "check_output.json")
        if name == "output check" and os.path.isfile(results_file):
            with open(results_file) as stream:
                results = json.load(stream)
            not_compared = []
            for ids, result in results.items():
                output = result["output"]
                not_compared += [line.strip() for line in output.splitlines() if "not compared" in line]
                message = first_errors(output, f"{ids} check failed")
                add_testcase(suite, f"output check {ids}", result["time"], result["failed"], message, output)
            if not_compared:
                skipped = f"{len(not_compared)} values not compared (compiler-sensitive)"
                add_testcase(suite, "values not compared", 0.0, False, "", "\n".join(not_compared), skipped)
            continue
        output = tail(log)
        add_testcase(suite, name, end - start, status, first_errors(output, f"{name} exit status {status}"), output)
    suite.set("time", f"{sum(end - start for _, _, start, end, _ in steps):.3f}")


def main():
    results_dir, output_file, status = sys.argv[1], sys.argv[2], int(sys.argv[3])
    combo = os.getenv("COMBO") or "unknown"
    properties = {
        "COMBO": combo,
        "IMAS_VERSION": os.getenv("IMAS_VERSION", "unknown"),
        "FC": os.getenv("FC", "unknown"),
        "git commit": git_commit(),
        "modules": os.getenv("LOADEDMODULES", ""),
        "RTOL": os.getenv("RTOL", ""),
        "actor sources": os.getenv("ACTOR_SOURCES", ""),
    }
    root = ET.Element("testsuites", name=f"HCD-WF regression {combo}")
    cases = {
        case: read_steps(results_dir, case)
        for case in os.listdir(results_dir)
        if os.path.isfile(os.path.join(results_dir, case, "steps.tsv"))
    }
    for case, steps in sorted((item for item in cases.items() if item[1]), key=lambda item: item[1][0][2]):
        case_suite(root, case, steps, combo, properties)
    if status and not len(root):
        suite = new_suite(root, f"{combo}.setup", datetime.datetime.now().isoformat(timespec="seconds"))
        message = f"st03-regression.sh stopped with exit status {status} before the first case (see the build log)"
        add_testcase(suite, "st03 setup", 0.0, True, message, message)
    for key in ("tests", "failures", "skipped"):
        root.set(key, str(sum(int(suite.get(key)) for suite in root)))
    ET.indent(root)
    ET.ElementTree(root).write(output_file, encoding="UTF-8", xml_declaration=True)
    print(f"> JUnit report {output_file}: {root.get('tests')} tests, {root.get('failures')} failures")


if __name__ == "__main__":
    sys.exit(main())
