# k8s-detective

An AI agent that diagnoses broken Kubernetes apps the way an experienced SRE
would. Describe a symptom, and it investigates with read-only tools, then
reports the root cause, its evidence, and a proposed fix. It never changes
anything.

**Status:** early. It covers three local failures so far. An eval suite,
approved fixes, and AWS support are planned.

## Quick start

You need a Mac or Linux machine with Docker running, plus `kind`, `kubectl` and
`uv` (`brew install kind kubectl uv`).

```bash
git clone https://github.com/oshorab/k8s-detective
cd k8s-detective
cp .env.example .env          # then add your Claude Console API key
./scripts/setup-cluster.sh
uv run pytest
uv run detective scenario run selector-mismatch
```

`scenario run` calls the Claude API, which costs money. Each run stops at 25
turns or about $0.50, whichever comes first. Change that with `--max-turns` and
`--max-budget`.

## Commands

| Command | What it does |
|---|---|
| `detective scenario list` | List the seeded failures |
| `detective scenario run NAME` | Break the sample app, diagnose it, grade the answer |
| `detective scenario break NAME` | Break the app without calling Claude |
| `detective scenario reset` | Make the app healthy again |
| `detective investigate "SYMPTOM"` | Diagnose the cluster as it is now |
| `detective mcp` | Serve the read-only tools over MCP |

Run them with `uv run`. The default model is `claude-sonnet-5-6`; override it
with `--model` or `DETECTIVE_MODEL`. Every run is saved under `runs/`, including
each tool call and its output.

## How it works

```
symptom ─> agent (Claude Agent SDK) ─> diagnosis + evidence + proposed fix
              │
              └─> MCP server: k8s_get, k8s_describe, k8s_logs, k8s_events
                     │  layer 1: fixed commands, allowlisted arguments
                     └─> kubectl as a read-only ServiceAccount
                            layer 2: RBAC allows get and list only
```

The sample app is two small services, `storefront` and `checkout`, in the `shop`
namespace of a local kind cluster.

## Guardrails

- **The code only reads.** Each tool builds one fixed `kubectl` command. The
  agent supplies values such as a namespace, never a flag or a command.
- **The cluster only allows reads.** The tools use a ServiceAccount that can get
  and list, and cannot see Secrets or ConfigMaps.
- **No other tools.** The agent has no shell, file, or web access.
- **Separate credentials.** Breaking and resetting the sample app uses a
  different kubeconfig, which the agent's tools never touch.
- **Your own kubeconfig is left alone.** Credentials live in `.detective/`.

Logs, events and resource specs are sent to the Claude API. They can contain
sensitive values, so think before pointing this at a cluster you care about.

## What this doesn't prove

The failures are seeded and have one cause each. Real incidents are messier. A
passing scenario shows that the agent can find that kind of fault, not that it
will handle a production outage.

## Development

```bash
uv run pytest                      # unit tests, plus read-only cluster checks
uv run pytest -m breaks_cluster    # break and reset the app for every scenario
./scripts/delete-cluster.sh        # remove the cluster
```

A scenario is one YAML file in `scenarios/`: the change that breaks the app, the
symptom the agent is told, and the expected answer.
