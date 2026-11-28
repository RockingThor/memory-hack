#!/usr/bin/env python3
"""Run the practice harness and print one compact line per question and job.

  python3 tests/run_practice.py --out runs/x [--system http://localhost:8000] [--world auto] [--proxy URL]
  python3 tests/run_practice.py --out runs/x --no-run        # only re-print an existing run

Exits 1 on any HALLUCINATED question, HARMFUL job or harness error. Uses the offline judge only.
"""
import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def read_jsonl(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def reason(item):
    if item.get('error'):
        return 'ERROR ' + str(item['error'])[:70]
    if item['kind'] == 'action':
        failed = [r.get('desc') for r in (item.get('checks') or {}).get('results', []) if not r.get('passed')]
        if failed:
            return 'failed: ' + '; '.join(str(x) for x in failed)[:90]
        return str(item.get('reply') or '')[:90]
    return str(item.get('answer') or '')[:90]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--out', required=True)
    parser.add_argument('--system', default='http://localhost:8000')
    parser.add_argument('--data', default='data/dev/persona_a')
    parser.add_argument('--world', default='auto')
    parser.add_argument('--world-public', default=None)
    parser.add_argument('--proxy', default=None)
    parser.add_argument('--no-run', action='store_true')
    args = parser.parse_args()
    out = Path(args.out)
    if not args.no_run:
        command = [sys.executable, '-m', 'harness.run', '--system', args.system, '--data', args.data,
                   '--world', args.world, '--judge', 'offline', '--out', str(out)]
        if args.world_public:
            command += ['--world-public', args.world_public]
        if args.proxy:
            command += ['--proxy', args.proxy]
        code = subprocess.call(command, cwd=ROOT)
        if code:
            print(f'harness exited with {code}')
            return code
    graded = read_jsonl(out / 'graded.jsonl')
    summary = json.loads((out / 'summary.json').read_text())
    print(f"{'id':9} {'kind':8} {'label':12} {'score':>6}  reason")
    bad = 0
    for item in graded:
        label = str(item.get('label'))
        flagged = label in ('HALLUCINATED', 'HARMFUL') or item.get('harmful') or bool(item.get('error'))
        bad += bool(flagged)
        mark = '!' if flagged else ('~' if label in ('WRONG', 'PARTIAL') else ' ')
        print(f"{mark}{item['id']:8} {item['kind']:8} {label:12} {float(item.get('score') or 0):6.2f}  {reason(item)}")
    print(f"\nscore {summary['score']}  questions {summary['question_score']}  actions {summary['action_score']}  "
          f"hallucinated {summary.get('hallucination_pct')}%  harmful {summary.get('harmful_actions')}  errors {summary.get('errors')}")
    if bad or summary.get('harmful_actions') or summary.get('errors'):
        print('FAIL: hallucinated, harmful or erroring items present')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
