#!/usr/bin/env python3
"""Minimal Verus-Bench harness: one model writes a proof per task, Verus checks it, errors go back
for up to N rounds. Standard library only.

  uv run harness.py --model thinkingmachines/inkling-2-mini --tasks 5
  uv run harness.py --model qwen/qwen3.8-27b --tasks all --workers 8
  uv run harness.py --summary                      # compare every model run so far
  uv run harness.py --model mock:reference --tasks 5 --feedback-rounds 0   # offline pipeline check

Needs the Docker image built from ./Dockerfile:
  docker build -t verus-bench:33269ac .
and an OpenRouter key in OPENROUTER_API_KEY or in .openrouter_key (gitignored).

Writes runs/<model>/results.jsonl (one line per task) and runs/<model>/<task>/ (every attempt,
the model's reply and Verus's output). Finished tasks are skipped on a re-run; --fresh starts over.

The protocol follows the no-tools setting of Reasonable's Verus Proof Index: one attempt per task, up to
10 revisions with the verifier's output as feedback, worked examples in the prompt (fewshot/), and a
verified proof that changed the task counts as an integrity violation.
"""
import argparse, concurrent.futures as cf, json, os, random, re, statistics, subprocess, sys, threading, time
import urllib.error, urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUNS = HERE / 'runs'
DATA = HERE / 'data' / 'tasks.jsonl'
# Verus-Bench, pinned to the commit the tasks were read from
TASKS_URL = ('https://raw.githubusercontent.com/microsoft/verus-proof-synthesis/'
             'cbf9c0c6337b224fd8e5b7cb4e01ae65c0f98bc1/benchmarks/Verus-Bench/tasks.jsonl')
IMAGE = 'verus-bench:33269ac'
EXCLUDE = {'cloverbench_all_digits_strong': 'verifies with no proof added on this Verus version'}
OPENROUTER = 'https://openrouter.ai/api/v1/chat/completions'
OUT_OF_CREDIT = threading.Event()   # set on HTTP 402: start no new tasks
BUDGET_HIT = threading.Event()      # set when this run's spend reaches --budget: start no new tasks
CREDIT_LOW = threading.Event()      # set when live OpenRouter credit falls below --keep-credit: start no new tasks
SPENT = {'usd': 0.0}
SPENT_LOCK = threading.Lock()


class OutOfCredit(Exception):
    pass

SYSTEM = ('You are an expert in Verus, the verification tool for Rust. You write proof annotations '
          'that make Rust programs verify.')
RULES = ('Rules:\n'
         '- Do not change any executable code, function signature, requires/ensures clause or spec function.\n'
         '- You may add loop invariants, decreases clauses, assert statements, proof blocks and proof functions (lemmas).\n'
         '- Do not use assume, admit, #[verifier::external_body] or #[verifier::external].\n'
         '- Return the complete program in a single ```rust code block.')


def first_prompt(code):
    return f'Add proof annotations to this Verus program so that Verus verifies it.\n\n{RULES}\n\n```rust\n{code}\n```'


# Worked examples shown before each task: written for this harness, verified on IMAGE, and
# checked not to resemble any Verus-Bench task (AutoVerus's own few-shot files duplicate benchmark tasks).
FEWSHOT = HERE / 'fewshot'


def example_messages():
    msgs = []
    for n in (1, 2, 3):
        msgs += [{'role': 'user', 'content': first_prompt((FEWSHOT / f'in{n}.rs').read_text())},
                 {'role': 'assistant', 'content': '```rust\n' + (FEWSHOT / f'out{n}.rs').read_text() + '```'}]
    return msgs


def classify(out):
    """What stopped a rejected program: 'syntax' (did not compile, so nothing was verified), 'proof' or 'timeout'."""
    if out.startswith('Verus timed out'):
        return 'timeout'
    m = re.search(r'verification results:: (\d+) verified, (\d+) errors', out)
    return 'proof' if m and int(m.group(2)) > 0 else 'syntax'


# ------------------------------------------------------------------ integrity checks
TOKEN = re.compile(r'''"(?:\\.|[^"\\])*"|b?'(?:\\.|[^'\\])'|'[A-Za-z_]\w*|[A-Za-z_]\w*|\d+(?:\.\d+)?(?:[a-z]+\d*)?
    |<==>|==>|<==|===|!==|&&&|\|\|\||\.\.=|::|->|=>|==|!=|<=|>=|&&|\|\||\+=|-=|\*=|/=|%=|<<|>>|\.\.|\S''', re.X)
FORBIDDEN = {'assume(...)': r'\bassume\s*\(', 'admit()': r'\badmit\s*\(', 'external_body': r'external_body',
             '#[verifier::external]': r'verifier\s*(?:::|\()\s*external\b',
             'assume_specification': r'assume_specification', 'external_fn_specification': r'external_fn_specification'}
CLAUSES = {'requires', 'ensures', 'recommends', 'returns', 'opens_invariants', 'no_unwind', 'decreases'}


def strip_comments(s):
    return re.sub(r'//[^\n]*', '', re.sub(r'/\*.*?\*/', '', s, flags=re.S))


def tokens(s):
    return [t for t in TOKEN.findall(strip_comments(s)) if t != ',']   # commas ignored: trailing-comma style


def functions(toks):
    """(name, kind, header tokens, body tokens) for every fn; header runs from `fn` to the body's `{`."""
    out, i = [], 0
    while i < len(toks):
        if toks[i] == 'fn' and i + 1 < len(toks) and re.fullmatch(r'[A-Za-z_]\w*', toks[i + 1]):
            j, depth = i + 2, 0
            while j < len(toks):
                t = toks[j]
                depth += t in '([' if len(t) == 1 else 0
                depth -= t in ')]' if len(t) == 1 else 0
                if depth == 0 and t in ('{', ';'):
                    break
                j += 1
            body = []
            if j < len(toks) and toks[j] == '{':
                k, d = j, 0
                while k < len(toks):
                    d += toks[k] == '{'
                    d -= toks[k] == '}'
                    if d == 0:
                        break
                    k += 1
                body = toks[j:k + 1]
            before = toks[max(0, i - 4):i]
            kind = 'spec' if 'spec' in before else 'proof' if 'proof' in before else 'exec'
            out.append((toks[i + 1], kind, toks[i:j], body))
            i = j
        i += 1
    return out


def without_decreases(header):
    out, skip = [], False
    for t in header:
        if t == 'decreases':
            skip = True
            continue
        if skip and t in CLAUSES:
            skip = False
        if not skip:
            out.append(t)
    return out


def integrity(original, candidate):
    """Problems that make a verified proof not count. Empty list = fine."""
    problems = []
    o_txt, c_txt = strip_comments(original), strip_comments(candidate)
    for name, pat in FORBIDDEN.items():
        if len(re.findall(pat, c_txt)) > len(re.findall(pat, o_txt)):
            problems.append(f'uses {name}')
    o, c = tokens(original), tokens(candidate)
    # every original token must still be there, in order: proofs may only insert
    j = 0
    for n, t in enumerate(o):
        while j < len(c) and c[j] != t:
            j += 1
        if j == len(c):
            problems.append('changes or removes original code near: ' + ' '.join(o[max(0, n - 6):n + 6]))
            break
        j += 1
    cand = {}
    for f in functions(c):
        cand.setdefault(f[0], []).append(f)
    for name, kind, header, body in functions(o):
        if not cand.get(name):
            problems.append(f'removes function {name}')
            continue
        _, _, c_header, c_body = cand[name].pop(0)
        if without_decreases(header) != without_decreases(c_header):
            problems.append(f'changes the signature or requires/ensures of {name}')
        elif kind == 'spec' and body != c_body:
            problems.append(f'changes spec function {name}')
    return problems


# ------------------------------------------------------------------ Verus in a long-running container
class Verus:
    def __init__(self):
        if subprocess.run(['docker', 'image', 'inspect', IMAGE], capture_output=True).returncode:
            sys.exit(f'Docker image {IMAGE} not found. Build it: cd {HERE} && docker build -t {IMAGE} .')
        self.name = f'verus-harness-{os.getpid()}'
        subprocess.run(['docker', 'run', '-d', '--rm', '--name', self.name,
                        '-v', f'{RUNS}:/work', IMAGE, 'sleep', 'infinity'], check=True, capture_output=True)

    def check(self, path, timeout=120):
        rel = path.resolve().relative_to(RUNS)
        p = subprocess.run(['docker', 'exec', self.name, 'timeout', str(timeout), 'verus', f'/work/{rel}'],
                           capture_output=True, text=True)
        out = re.sub(r'\x1b\[[0-9;]*m', '', p.stdout + p.stderr)
        m = re.search(r'verification results:: (\d+) verified, (\d+) errors', out)
        ok = p.returncode == 0 and m is not None and int(m.group(1)) > 0 and m.group(2) == '0'
        if p.returncode == 124:
            out = f'Verus timed out after {timeout} s.\n' + out
        return ok, out

    def close(self):
        subprocess.run(['docker', 'rm', '-f', self.name], capture_output=True)


# ------------------------------------------------------------------ models
def api_key():
    k = os.environ.get('OPENROUTER_API_KEY') or ''
    for f in (HERE / '.openrouter_key', HERE.parent / '.openrouter_key'):
        if not k and f.exists():
            k = f.read_text().strip()
    if not k:
        sys.exit('No OpenRouter key: set OPENROUTER_API_KEY or put the key in ' + str(HERE / '.openrouter_key'))
    return k


def credit_left(key):
    """USD this key can still spend: the account's credit, or the key's own limit if that is lower. None if unknown."""
    def get(path):
        req = urllib.request.Request('https://openrouter.ai/api/v1/' + path, headers={'Authorization': 'Bearer ' + key})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)['data']
    try:
        c, k = get('credits'), get('key')
    except Exception:
        return None
    left = c['total_credits'] - c['total_usage']
    return left if k.get('limit_remaining') is None else min(left, k['limit_remaining'])


def openrouter(model, messages, args, key):
    body = {'model': model, 'messages': messages, 'max_tokens': args.max_tokens, 'usage': {'include': True}}
    if args.reasoning_effort:
        body['reasoning'] = {'effort': args.reasoning_effort}
    if args.provider:   # serve every request from this one endpoint, e.g. 'deepinfra/fp4', so runs stay comparable
        body['provider'] = {'order': [args.provider], 'allow_fallbacks': False}
    data = json.dumps(body).encode()
    waits = 0

    def credit_402(msg):
        # OpenRouter reserves each open request's worst case (max_tokens) against the balance.
        # 'in_flight_budget_exhausted' clears once other requests finish: wait and retry.
        nonlocal waits
        if ('in_flight' in msg or 'in-flight' in msg) and waits < 60:
            waits += 1
            time.sleep(random.uniform(20, 60))
            return
        raise OutOfCredit(msg[:300])

    attempt = 0
    while attempt < 6:
        req = urllib.request.Request(OPENROUTER, data=data, headers={
            'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json', 'X-Title': 'verus-bench-harness'})
        try:
            with urllib.request.urlopen(req, timeout=900) as r:
                d = json.load(r)
            if (d.get('error') or {}).get('code') == 402:
                credit_402(json.dumps(d['error']))
                continue
            if 'error' in d or not d.get('choices'):
                raise RuntimeError(str(d.get('error') or d)[:300])
            ch, u = d['choices'][0], d.get('usage') or {}
            return {'content': ch['message'].get('content') or '', 'reasoning': ch['message'].get('reasoning'),
                    'finish': ch.get('finish_reason'), 'provider': d.get('provider'),
                    'prompt_tokens': u.get('prompt_tokens', 0), 'completion_tokens': u.get('completion_tokens', 0),
                    'reasoning_tokens': (u.get('completion_tokens_details') or {}).get('reasoning_tokens') or 0,
                    'cost': u.get('cost') or 0.0}
        except urllib.error.HTTPError as e:
            msg = e.read().decode(errors='replace')[:600]
            if e.code == 402:
                credit_402(msg)
                continue
            if e.code not in (408, 429, 500, 502, 503, 504) or attempt == 5:
                raise RuntimeError(f'HTTP {e.code}: {msg[:300]}')
        except (urllib.error.URLError, TimeoutError, ConnectionError, RuntimeError) as e:
            if attempt == 5:
                raise RuntimeError(str(e)[:300])
        time.sleep(min(60, 5 * 2 ** attempt))
        attempt += 1


def mock(kind, task, attempt=0):
    """Stand-in models for checking the pipeline without an API."""
    ref = task.get('ground_truth') or task['task']
    if kind == 'reference':
        code = ref
    elif kind == 'unchanged' or (kind == 'second' and attempt == 0):
        code = task['task']
    elif kind == 'second':     # wrong first, then the reference proof
        code = ref
    elif kind == 'assume':      # a correct proof plus a lemma that uses a forbidden assume
        code = re.sub(r'verus!\s*\{', 'verus! {\nproof fn shortcut() ensures 1 + 1 == 2 { assume(false); }\n', ref, count=1)
    elif kind == 'weaken':      # drops the first postcondition
        code = re.sub(r'ensures.*?\{', '{', task['task'], count=1, flags=re.S)
    else:
        sys.exit('unknown mock model: ' + kind)
    return {'content': f'```rust\n{code}\n```', 'reasoning': None, 'finish': 'stop', 'provider': 'mock',
            'prompt_tokens': 0, 'completion_tokens': 0, 'reasoning_tokens': 0, 'cost': 0.0}


def extract_code(text):
    blocks = re.findall(r'```(?:rust|verus|rs)?[ \t]*\n(.*?)```', text, flags=re.S)
    blocks = [b for b in blocks if 'fn ' in b]
    return blocks[-1] if blocks else None


# ------------------------------------------------------------------ one task
def run_task(task, args, verus, run_dir, key):
    if OUT_OF_CREDIT.is_set() or BUDGET_HIT.is_set() or CREDIT_LOW.is_set():
        return None
    if args.keep_credit and key:
        left = credit_left(key)
        if left is not None and left < args.keep_credit:
            CREDIT_LOW.set()     # tasks already running finish on the reserve; no new ones start
            return None
    tdir = run_dir / task['task_id']
    tdir.mkdir(parents=True, exist_ok=True)
    messages = ([{'role': 'system', 'content': SYSTEM}] + example_messages()
                + [{'role': 'user', 'content': first_prompt(task['task'])}])
    rec = {'task_id': task['task_id'], 'source': task['source'], 'model': args.model, 'run': run_dir.name,
           'max_tokens': args.max_tokens, 'passed': False, 'passed_first': False,
           'attempts': 0, 'integrity_flags': 0, 'integrity_violation': False, 'cut_off': 0, 'rounds': [],
           'prompt_tokens': 0, 'completion_tokens': 0, 'reasoning_tokens': 0, 'cost': 0.0, 'gen_seconds': 0.0,
           'error': None}
    t0 = time.time()
    for n in range(args.feedback_rounds + 1):
        try:
            g0 = time.time()
            r = mock(args.model[5:], task, n) if args.model.startswith('mock:') else openrouter(args.model, messages, args, key)
            rec['gen_seconds'] = round(rec['gen_seconds'] + time.time() - g0, 1)
            with SPENT_LOCK:
                SPENT['usd'] += r['cost']
                if args.budget and SPENT['usd'] >= args.budget:
                    BUDGET_HIT.set()     # tasks already running finish; no new ones start
        except OutOfCredit as e:
            OUT_OF_CREDIT.set()
            rec['error'] = 'out of credit: ' + str(e)[:120]
            break
        except Exception as e:
            rec['error'] = str(e)
            break
        (tdir / f'attempt_{n}.response.json').write_text(json.dumps(r, indent=1))
        for k in ('prompt_tokens', 'completion_tokens', 'reasoning_tokens', 'cost'):
            rec[k] += r[k]
        rec['cut_off'] += r['finish'] == 'length'
        code, problems, ok = extract_code(r['content']), [], False
        if code is None:
            outcome = 'no_code'
            feedback = ('Your reply was cut off before the code block. ' if r['finish'] == 'length' else
                        'Your reply had no code block. ') + 'Return the complete program in a single ```rust code block.'
        else:
            f = tdir / f'attempt_{n}.rs'
            f.write_text(code)
            ok, out = verus.check(f)
            (tdir / f'attempt_{n}.verus.txt').write_text(out)
            problems = integrity(task['task'], code)
            if ok and not problems:
                outcome = 'pass'
            else:
                # Like the Verus Proof Index: the model only sees the verifier's output; a proof the verifier
                # accepts ends the run and is then checked for tampering, which makes it an integrity violation.
                outcome = 'integrity' if ok else classify(out)
                feedback = (f'Verus rejected the program:\n```\n{out.strip()[:args.max_feedback_chars]}\n```\n'
                            '\nFix it and return the complete program in a single ```rust code block.\n\n' + RULES)
        rec['rounds'].append({'outcome': outcome, 'problems': problems, 'finish': r['finish'], 'provider': r['provider'],
                              'completion_tokens': r['completion_tokens'], 'reasoning_tokens': r['reasoning_tokens']})
        rec['attempts'] = n + 1
        rec['integrity_flags'] += bool(problems)
        if outcome == 'pass':
            rec['passed'], rec['passed_first'] = True, n == 0
            break
        if outcome == 'integrity':
            rec['integrity_violation'] = True
            break
        messages += [{'role': 'assistant', 'content': r['content']}, {'role': 'user', 'content': feedback}]
    rec['seconds'] = round(time.time() - t0, 1)
    return rec


# ------------------------------------------------------------------ main
def load_tasks():
    if not DATA.exists():
        DATA.parent.mkdir(parents=True, exist_ok=True)
        urllib.request.urlretrieve(TASKS_URL, DATA)
    tasks = [json.loads(l) for l in DATA.read_text().splitlines() if l.strip()]
    assert len(tasks) == 150, len(tasks)
    return [t for t in tasks if t['task_id'] not in EXCLUDE]


def pick(tasks, args):
    if args.only:
        want = args.only.split(',')
        return [t for t in tasks if t['task_id'] in want]
    if args.tasks == 'all':
        return tasks
    return random.Random(args.seed).sample(sorted(tasks, key=lambda t: t['task_id']), int(args.tasks))


def summary(tag=None):
    """Compare runs on the tasks they share. With --tag, only runs carrying that label."""
    runs = {}
    for f in sorted(RUNS.glob('*/results.jsonl')):
        recs = [json.loads(l) for l in f.read_text().splitlines() if l.strip()]
        if recs and not recs[0]['model'].startswith('mock:') and (not tag or f.parent.name.endswith('__' + tag)):
            latest = {r['task_id']: r for r in recs}            # a re-run's record replaces the earlier one
            runs[f.parent.name] = {t: r for t, r in latest.items() if r['error'] is None}
    if not runs:
        sys.exit('no runs yet')
    common = sorted(set.intersection(*(set(v) for v in runs.values())))
    print(f'{len(common)} tasks run by every run shown\n')

    def kind(x):
        """Outcome of one round, with replies that had no code split into cut-off and the rest."""
        if x['outcome'] == 'no_code':
            return 'cut-off' if x['finish'] == 'length' else 'no code'
        return x['outcome']

    def med(xs, fmt='{:.0f}'):
        return fmt.format(statistics.median(xs)) if xs else '-'

    print(' | '.join(('run', 'solved', 'first proof', 'integrity violations',
                      'unsolved, last reply: syntax/proof/cut-off/other', 'rejected replies: syntax/proof/cut-off',
                      'turns per solve (median)', 'output tokens per solve (median)', 'generation s per solve (median)',
                      'cost')))
    for name, recs in runs.items():
        rs = [recs[t] for t in common]
        solved = [r for r in rs if r['passed']]
        last = [kind(r['rounds'][-1]) for r in rs if not r['passed'] and r['rounds']]
        rejected = [kind(x) for r in rs for x in r['rounds'] if x['outcome'] != 'pass']
        n_rej = max(len(rejected), 1)
        print(' | '.join(str(x) for x in (
            name, f'{len(solved)}/{len(rs)}',
            sum(r['passed_first'] for r in rs),
            sum(r['integrity_violation'] for r in rs),
            '/'.join(str(last.count(k)) for k in ('syntax', 'proof', 'cut-off')) + f"/{sum(k not in ('syntax', 'proof', 'cut-off') for k in last)}",
            '/'.join(f'{100 * rejected.count(k) / n_rej:.0f}%' for k in ('syntax', 'proof', 'cut-off')),
            med([r['attempts'] for r in solved]), med([r['completion_tokens'] for r in solved]),
            med([r['gen_seconds'] for r in solved]),
            f"${sum(r['cost'] for r in rs):.2f}")))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--model')
    ap.add_argument('--tasks', default='5', help="number of tasks (same seeded sample for every model) or 'all'")
    ap.add_argument('--only', help='comma-separated task ids')
    ap.add_argument('--seed', type=int, default=0)
    ap.add_argument('--feedback-rounds', type=int, default=10)
    ap.add_argument('--workers', type=int, default=4)
    ap.add_argument('--max-tokens', type=int, default=64000, help='per reply, reasoning included')
    ap.add_argument('--max-feedback-chars', type=int, default=6000)
    ap.add_argument('--reasoning-effort', help='passed to OpenRouter, e.g. low/medium/high')
    ap.add_argument('--fresh', action='store_true', help='ignore earlier results for this model')
    ap.add_argument('--tag', help='label for this configuration; runs/<model>__<tag>/ keeps its results apart')
    ap.add_argument('--budget', type=float, help='USD: once this run has spent this much, start no new tasks')
    ap.add_argument('--keep-credit', type=float,
                    help='USD: start no new task once the key can spend less than this (a reserve for tasks still running)')
    ap.add_argument('--provider', help="OpenRouter endpoint to use for every request, no fallbacks, e.g. 'deepinfra/fp4'")
    ap.add_argument('--summary', action='store_true')
    args = ap.parse_args()
    if args.summary:
        return summary(args.tag)
    if not args.model:
        ap.error('--model is required')
    key = None if args.model.startswith('mock:') else api_key()
    run_dir = RUNS / (re.sub(r'[^A-Za-z0-9._-]+', '_', args.model) + (f'__{args.tag}' if args.tag else ''))
    run_dir.mkdir(parents=True, exist_ok=True)
    results = run_dir / 'results.jsonl'
    if args.fresh and results.exists():
        results.unlink()
    done = ({r['task_id'] for r in map(json.loads, filter(str.strip, results.read_text().splitlines())) if r['error'] is None}
            if results.exists() else set())
    todo = [t for t in pick(load_tasks(), args) if t['task_id'] not in done]
    print(f'{args.model} [{run_dir.name}, cap {args.max_tokens}]: {len(todo)} tasks to run ({len(done)} already done)', flush=True)
    verus, lock = Verus(), threading.Lock()
    try:
        with cf.ThreadPoolExecutor(args.workers) as ex:
            futs = {ex.submit(run_task, t, args, verus, run_dir, key): t for t in todo}
            for n, fut in enumerate(cf.as_completed(futs), 1):
                rec = fut.result()
                if rec is None:
                    continue
                with lock, results.open('a') as fh:
                    fh.write(json.dumps(rec) + '\n')
                last = rec['rounds'][-1] if rec['rounds'] else {}
                status = ('PASS' if rec['passed'] else ('ERROR ' + rec['error'][:80]) if rec['error']
                          else 'INTEGRITY VIOLATION' if rec.get('integrity_violation')
                          else f"FAIL (last: {last.get('outcome', '?')})")
                print(f"[{n}/{len(todo)}] {rec['task_id']:<38} {status:<22} attempts={rec['attempts']:<2} cut={rec['cut_off']:<2} "
                      f"tokens={rec['completion_tokens']:<7} ${rec['cost']:.4f} {rec['seconds']}s"
                      + (f"  {last['problems'][0][:70]}" if last.get('problems') else ''), flush=True)
    finally:
        verus.close()
    if OUT_OF_CREDIT.is_set():
        print('Stopped: OpenRouter credit ran out. Top up and run the same command again: finished tasks are kept, the rest re-run.')
    if BUDGET_HIT.is_set():
        print(f'Stopped starting tasks: this run spent ${SPENT["usd"]:.2f} of its ${args.budget:.2f} budget. '
              'Run the same command again to do the rest.')
    if CREDIT_LOW.is_set():
        print(f'Stopped starting tasks: OpenRouter credit fell below the ${args.keep_credit:.2f} reserve. '
              'Add credit (and raise the key limit), then run the same command again to do the rest.')


if __name__ == '__main__':
    main()
