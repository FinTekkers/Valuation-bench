# Testing a model on Valuation Bench

Every model gets the same prompt (`src/valuation_bench/prompt.py`), the same
system prompt, and in the tool-use track the same single tool. Don't change
any of them: results are only comparable when nothing but the model differs.

## The rules

- **Closed-book track:** no tools, no code execution, no retrieval.
- **Tool-use track:** exactly one tool, "run Python 3 with numpy". No
  internet, no finance libraries (QuantLib, etc.), at most 12 tool calls per
  task. The reference sandbox (`scripts/vbpy`) enforces this.
- One attempt per task. No retries on wrong answers, no majority voting.
- The model's reply must end with a fenced `json` block
  `{"answers": {...}}`. A missing or unparseable block scores zero for that task.
- Report the model's exact name and version, the date, and the decoding
  settings (temperature etc.) you used.

## Setup

```sh
git clone https://github.com/FinTekkers/Valuation-bench && cd Valuation-bench
bash scripts/checks/install.sh          # .venv with the package
```

Linux is needed for the tool-use sandbox (`unshare -n` via sudo).

## Option 1: a built-in adapter

| Adapter | For | Environment |
|---|---|---|
| `anthropic:<model>` | Claude via the Anthropic API | `ANTHROPIC_API_KEY` |
| `openai:<model>` | OpenAI, and any OpenAI-compatible API: Google Gemini (OpenAI-compatible endpoint), Mistral, DeepSeek, xAI, Together, Fireworks, Groq, OpenRouter, or a local vLLM / Ollama / llama.cpp server | `OPENAI_API_KEY`, `OPENAI_BASE_URL` |
| `claude-cli:<model>` | Claude through a local Claude Code CLI | a logged-in `claude` |

```sh
.venv/bin/valuation-bench run --tasks tasks/dev --adapter openai:gpt-5 \
    --track closed-book --set dev --out runs/gpt-5-closed
.venv/bin/valuation-bench run --tasks tasks/dev --adapter openai:gpt-5 \
    --track tool-use --set dev --out runs/gpt-5-tools
```

Examples of `OPENAI_BASE_URL`:

| Provider | `OPENAI_BASE_URL` |
|---|---|
| OpenAI | `https://api.openai.com/v1` (default) |
| Google Gemini | `https://generativelanguage.googleapis.com/v1beta/openai` |
| Mistral | `https://api.mistral.ai/v1` |
| DeepSeek | `https://api.deepseek.com/v1` |
| OpenRouter | `https://openrouter.ai/api/v1` |
| Local vLLM / Ollama | `http://localhost:8000/v1` / `http://localhost:11434/v1` |

`runs/<name>/summary.json` holds the score overall, by area and by level,
and the misses grouped by diagnosis (e.g. which convention the model used
instead of the right one). `results.jsonl` has every output.

A run resumes where it stopped if you rerun the same command.

## Option 2: any other model or agent

Export the prompts, run them however you like, then grade:

```sh
.venv/bin/valuation-bench prompts --tasks tasks/dev > prompts.jsonl
# for each line: send "prompt" to your model (honouring the track's rules),
# write {"id": ..., "track": ..., "reply": "<full reply text>"} to replies.jsonl
.venv/bin/valuation-bench grade --tasks tasks/dev --replies replies.jsonl \
    --model "my-model-2026-12" --out runs/my-model
```

## Getting onto the leaderboard

The leaderboard at https://www.fintekkers.org/benchmark scores the **private
test set**, which isn't published. Use the dev set to check your setup, then
get in touch through https://www.fintekkers.org/contactus with:

- the model name and version, and both tracks' dev-set `summary.json`;
- either an endpoint we can call (OpenAI-compatible or Anthropic, with a
  time-limited key), or a runner we can execute (a container or script that
  reads `prompts.jsonl` and writes `replies.jsonl` with no other network access).

We run the test set once per model version and publish the result with the
run date and benchmark version. Each quarter's refreshed test set is run
again for the models on the board.
