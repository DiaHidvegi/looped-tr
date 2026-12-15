# Looped vs non-looped models on Verus proofs

A small test of whether a looped transformer writes Verus proofs as well as a non-looped model of similar size.
Inkling 2 Mini (looped) against Qwen3.8-27B (not looped), on 50 Verus-Bench tasks, through OpenRouter.

## Results

50 tasks, run on 14 Dec 2026. Per-task figures are medians over solved tasks.

|                                  | Inkling 2 Mini | Qwen3.8-27B |
|----------------------------------|---------------:|------------:|
| Solved                           |        34 / 50 |     38 / 50 |
| Solved on the first attempt      |              8 |           6 |
| Output tokens per solved task    |            23k |         77k |
| Generation time per solved task  |        1.6 min |     8.7 min |
| Cost, all 50 tasks               |          $1.34 |       $9.52 |
| Integrity violations             |              0 |           0 |

- The accuracy gap is within noise: the models split on 10 tasks, 7 to Qwen and 3 to Inkling (sign test, p ≈ 0.34).
- They fail differently. 56% of Qwen's failed attempts did not compile; 55% of Inkling's compiled but the proof did not hold.
- Time and cost depend on the host as well as the model: every Inkling request was served by DeepInfra (4-bit), every Qwen request by Tenstorrent (8-bit). Token counts do not depend on the host.
- The two models also differ in training data and recipe, so this compares two models, not looped against non-looped in isolation.

## Setup

You need Docker, [uv](https://docs.astral.sh/uv/) and an OpenRouter API key.

1. Build the Verus image: Verus at the commit Verus-Bench is pinned to, with Z3 4.12.5. It compiles both, so the first build takes a while and the image is about 5 GB.

   ```sh
   cd verus-harness
   docker build -t verus-bench:33269ac .
   ```

   Tested on Apple Silicon. The Dockerfile has no architecture-specific steps, so x86-64 should work too, but it is untested.

2. Create the Python environment. The harness uses the standard library only; uv pins the Python version.

   ```sh
   uv sync
   ```

3. Set your OpenRouter key, either `export OPENROUTER_API_KEY=...` or in a `.openrouter_key` file at the repo root (gitignored).

## Run

From `verus-harness/`, with Docker running:

```sh
# Check the pipeline offline: no API calls, no cost
uv run harness.py --model mock:reference --tasks 5 --feedback-rounds 0 --tag check

# The 50-task test
uv run harness.py --model thinkingmachines/inkling-2-mini --tasks 50 --tag mine
uv run harness.py --model qwen/qwen3.8-27b --tasks 50 --tag mine

# Compare runs on the tasks they share
uv run harness.py --summary --tag mine
uv run harness.py --summary --tag 50task-vpi    # our results
```

- `--tasks 50` draws the same seeded sample for every model. `--tasks all` runs all 149 tasks.
- Use your own `--tag`. Our runs are stored under `50task-vpi`, so reusing that tag would skip every task.
- Running the same command again resumes the run and keeps finished tasks.
- `--budget USD` stops starting new tasks once the run has spent that much. Our runs cost $1.34 and $9.52.
- `--provider` pins one OpenRouter host (for example `deepinfra/fp4`), so repeat runs stay comparable.
- `uv run harness.py --help` lists the other options.

## How a task runs

1. The model gets a system prompt, three worked examples (`fewshot/`, written for this harness and unlike any benchmark task), then the task: a Verus program without its proof annotations.
2. It returns the whole program, and Verus checks it in the Docker container.
3. If Verus rejects it, the model sees the verifier's output and tries again: up to 10 fixes, 11 attempts in all.
4. A proof that Verus accepts still fails if it changes the code, signatures or specs, or uses `assume`, `admit` or `external_body`. That counts as an integrity violation and ends the task.
5. Each reply may use up to 64k output tokens, reasoning included.

This follows the no-tools setting of Reasonable's Verus Proof Index, with our own prompt and examples, since the Index does not publish its prompt.
One task, `cloverbench_all_digits_strong`, is left out because it verifies with no proof added on this Verus version.

## Output

- `runs/<model>__<tag>/results.jsonl`: one line per task, with the outcome of each attempt, tokens, cost and time.
- `runs/<model>__<tag>/<task>/`: every attempt, with the model's reply, the extracted program and Verus's output.

Only the result files of the two reported runs are committed. Everything else under `runs/` is gitignored.

## Files

| Path | What it is |
|------|------------|
| `verus-harness/harness.py` | The harness |
| `verus-harness/Dockerfile` | The Verus and Z3 image |
| `verus-harness/fewshot/` | The three worked examples |
| `verus-harness/runs/*__50task-vpi/results.jsonl` | Our results |

The tasks are downloaded on the first run from [microsoft/verus-proof-synthesis](https://github.com/microsoft/verus-proof-synthesis), pinned to a commit.

## License

MIT, see [LICENSE](LICENSE). The Verus-Bench tasks are downloaded from their own repository and keep its license.
