"""Compare the three read modes in all six execution orders on the offline web replay.

    uv run --locked python scripts/benchmark-reads.py
    uv run --locked python scripts/benchmark-reads.py --output-dir /path/to/results

Each run creates a new directory with six raw JSON reports, turns.csv and summary.json.
Timing is final text to full text reply over loopback. Only turns whose scenario passed
in all three modes contribute to median and nearest-rank p95. All calls count toward
pass/fail totals. Exit 1 means at least one scenario failed.
"""
import argparse
from collections import Counter
import csv
from itertools import permutations
import json
from math import ceil
import multiprocessing
import os
from pathlib import Path
from statistics import median
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True
from cielink import replay


def run_round(order, output):
    # A fresh worker per order keeps process startup and import effects balanced.
    with tempfile.TemporaryDirectory(dir=output) as temp:
        os.chdir(temp)
        tempfile.tempdir = temp
        os.environ.update(CIELINK_DEMO_ADDRESS_DB=str(Path(temp) / 'addresses.db'),
                          CIELINK_LIVE_ADVISOR='0', CIELINK_CALL_ANALYSIS='0',
                          CIELINK_ALLOW_RAW_RECORDINGS='0', CIELINK_LLM_PROVIDER='rules')
        replay.MODES = order
        try:
            return replay.run()
        finally:
            os.chdir(output)  # Windows cannot remove a directory while it is the cwd.


def save_json(path, obj):
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')


def summarize(output, reports, cases):
    modes = replay.MODES
    totals = {mode: Counter() for mode in modes}
    times = {mode: [] for mode in modes}
    with (output / 'turns.csv').open('w', encoding='utf-8-sig', newline='') as f:
        writer = csv.writer(f, delimiter=';')
        writer.writerow(['round', 'mode_order', 'scenario', 'turn', *[m + '_ms' for m in modes],
                         'matched', *[m + '_result' for m in modes]])
        for index, (order, report) in enumerate(reports, 1):
            results = {}
            for mode in modes:
                results[mode] = {c['scenario']: c for c in report['results'][mode]}
                agg = report['aggregate'][mode]
                totals[mode].update({k: agg[k] for k in ('calls', 'passed', 'read_starts', 'unused_reads')})
            for case in cases:
                name = case['id']
                calls = [results[mode][name] for mode in modes]
                matched = all(not call['failures'] for call in calls)
                status = [' / '.join(call['failures']) or 'ok' for call in calls]
                for turn in range(len(case['turns'])):
                    cells = []
                    for mode, call in zip(modes, calls):
                        measured = call.get('local_final_to_reply_ms', [])
                        cells.append(measured[turn] if turn < len(measured) else None)
                        if matched:
                            times[mode].append(measured[turn])
                    writer.writerow([index, ','.join(order), name, turn + 1, *cells, int(matched), *status])
    summary = {}
    for mode in modes:
        values = sorted(times[mode])
        summary[mode] = dict(totals[mode], matched_turns=len(values),
                             p50_ms=round(median(values), 4) if values else None,
                             p95_ms=round(values[ceil(.95 * len(values)) - 1], 4) if values else None)
    save_json(output / 'summary.json', summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--output-dir', type=Path, default=ROOT / 'local-data',
                        help='parent for a new benchmark-reads-* directory (default: local-data)')
    parent = parser.parse_args().output_dir.resolve()
    parent.mkdir(parents=True, exist_ok=True)
    output = Path(tempfile.mkdtemp(prefix='benchmark-reads-', dir=parent))
    print(output, flush=True)
    cases = json.loads(replay.CORPUS.read_text(encoding='utf-8'))
    reports = []
    with multiprocessing.get_context('spawn').Pool(processes=1, maxtasksperchild=1) as pool:
        for index, order in enumerate(permutations(replay.MODES), 1):
            report = pool.apply(run_round, (order, output))
            save_json(output / f'round-{index}.json', report)
            reports.append((order, report))
            print(f'{index}/6: {", ".join(order)}', flush=True)
    summary = summarize(output, reports, cases)
    print(json.dumps(summary, indent=2))
    return int(any(row['passed'] != row['calls'] for row in summary.values()))


if __name__ == '__main__':
    raise SystemExit(main())
