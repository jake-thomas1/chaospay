"""Turn results into text for people, and JSON or JUnit XML for CI systems."""

import json
from dataclasses import asdict
from xml.etree import ElementTree as ET

from chaospay.runner.suite import ScenarioResult, SuiteResult

_LABEL = {"passed": "PASS", "failed": "FAIL", "error": "ERROR"}


def line(result: ScenarioResult) -> str:
    faults = ", ".join(f"{name} x{count}" for name, count in result.faults.items())
    lines = [
        f"{_LABEL[result.verdict]:<5}  {result.scenario:<24} {result.duration_s:>5.1f}s"
        f"  {faults or 'no faults injected'}"
    ]
    if result.error:
        lines.append(f"         {result.error}")
    lines += [
        f"         {f['order_reference']}: {f['problem']} - {f['explanation']}"
        for f in result.findings
    ]
    return "\n".join(lines)


def summary(suite: SuiteResult) -> str:
    counts = {v: sum(r.verdict == v for r in suite.results) for v in _LABEL}
    return (
        f"{_LABEL[suite.verdict]}: {suite.shop_name}, seed {suite.seed}: "
        f"{counts['passed']} passed, {counts['failed']} failed, {counts['error']} errors"
    )


def to_json(suite: SuiteResult) -> str:
    return json.dumps({**asdict(suite), "verdict": suite.verdict}, indent=2) + "\n"


def to_junit(suite: SuiteResult) -> str:
    root = ET.Element(
        "testsuite",
        name=f"chaospay.{suite.shop_name}",
        tests=str(len(suite.results)),
        failures=str(sum(r.verdict == "failed" for r in suite.results)),
        errors=str(sum(r.verdict == "error" for r in suite.results)),
        time=f"{sum(r.duration_s for r in suite.results):.2f}",
    )
    for result in suite.results:
        case = ET.SubElement(
            root,
            "testcase",
            classname=f"chaospay.{suite.shop_name}",
            name=result.scenario,
            time=f"{result.duration_s:.2f}",
        )
        if result.verdict != "passed":
            tag = "failure" if result.verdict == "failed" else "error"
            message = result.error or f"{len(result.findings)} finding(s)"
            ET.SubElement(case, tag, message=message).text = line(result)
    ET.indent(root)
    return ET.tostring(root, encoding="unicode", xml_declaration=True) + "\n"
