"""Replay CADTest reports through the staged S2 modeling acceptance."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
from uuid import uuid4

from benchmark.cad_test_report import write_html_report
from cadtest.modeling import annotate_report, validate_contract


def _write(report: dict, output: Path) -> None:
    output.mkdir(parents=True, exist_ok=False)
    report_path = output / "report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    write_html_report(report_path)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("replay",))
    parser.add_argument("--contract", required=True, type=Path)
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    try:
        contract_bytes = args.contract.read_bytes()
        contract = validate_contract(json.loads(contract_bytes.decode("utf-8-sig")))
        source_bytes = args.input.read_bytes()
        source = json.loads(source_bytes.decode("utf-8-sig"))
        if not isinstance(source, dict) or not isinstance(source.get("cases"), list):
            raise ValueError("S2 replay requires a report with cases")
        report = annotate_report(source, contract)
        report["stage_acceptance_metadata"].update(
            mode="historical_diagnostic_replay",
            source_report_sha256=hashlib.sha256(source_bytes).hexdigest(),
            contract_source_sha256=hashlib.sha256(contract_bytes).hexdigest(),
        )
        output = (args.out or Path(__file__).parent / "reports" / "s2" /
                  (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ_") + uuid4().hex[:8])).resolve()
        _write(report, output)
        counts = report["stage_summary"]["S2"]
        print(output / "report.html")
        print(json.dumps(counts, ensure_ascii=False))
        return 0 if counts["total"] > 0 and counts["undetermined"] == 0 else 1
    except (ValueError, OSError, TypeError, KeyError, json.JSONDecodeError) as exc:
        print("S2 input/output error: " + str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
