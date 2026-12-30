# k8s-detective

An AI agent that diagnoses broken Kubernetes apps the way an experienced SRE
would. Describe a symptom, and it investigates with read-only tools, then
reports the root cause, the evidence, and a proposed fix. Nothing changes until
a person approves it.

**Latest eval:** 30 of 30 runs correct across 10 seeded failures, averaging 10 turns,
14 seconds and about $0.04 per run. On five harder failures, where the symptom
points away from the cause, it got 14 of 15. On AWS it diagnosed 7 of 7 failures
caused by IAM, networking or cluster access, in one run each. It also found both of
two faults, and correctly reported that nothing was wrong, in 3 of 3 runs each. All
of these are small, seeded failures; see
[what this does and doesn't show](#what-this-does-and-doesnt-show).

![A real run: the agent finds the cause of a failure](docs/demo.svg)

## Why

When an app breaks, someone runs a dozen `kubectl` commands, reads logs, and
pieces together the cause. That person may be on call at 2 a.m., or in a cluster
they have never seen. This project explores how much of that investigation an
agent can do safely, and measures how often it is right.

## Quick start

You need a Mac or Linux machine with Docker running, plus `kind`, `kubectl` and
`uv` (`brew install kind kubectl uv`).

```bash
git clone https://github.com/oshorab/k8s-detective
cd k8s-detective
cp .env.example .env          # then add your Claude Console API key
./scripts/setup-cluster.sh
uv run detective scenario run selector-mismatch
uv run detective apply        # review the fix, then type y to apply it
```

Diagnosing a scenario calls the Claude API and usually costs a few cents. Each
run stops at 25 turns or about $0.50, whichever comes first. The turn counts below
can be higher than 25, because they also count tool calls made at the same time.

## Results

Model `claude-sonnet-5-6`, 2026-12-24, 3 runs per scenario on a local cluster.
Costs are estimates. Raw data: [`results/local-sonnet-5-6.json`](results/local-sonnet-5-6.json).

| Scenario | Correct | Avg turns | Avg time | Avg cost |
|---|---|---|---|---|
| cluster-dns | 3/3 | 13.7 | 20s | $0.048 |
| crash-loop-env | 3/3 | 10.3 | 13s | $0.040 |
| image-tag-typo | 3/3 | 8.0 | 11s | $0.033 |
| memory-limit | 3/3 | 9.3 | 15s | $0.046 |
| missing-storage-class | 3/3 | 9.0 | 15s | $0.033 |
| network-policy | 3/3 | 10.7 | 15s | $0.038 |
| quota-exceeded | 3/3 | 7.0 | 11s | $0.024 |
| rbac-forbidden | 3/3 | 13.7 | 18s | $0.047 |
| readiness-probe-port | 3/3 | 9.0 | 11s | $0.028 |
| selector-mismatch | 3/3 | 10.3 | 13s | $0.032 |
| **Total** | **30/30** | 10.1 | 14s | $0.037 |

Each scenario breaks a healthy app, tells the agent only the symptom, and checks
two things: the root-cause category, from a fixed list, and the exact resource at
fault. Both must match. The list had 15 categories for the runs above and on EKS.
It had 17 for the misleading symptoms, and has 18 now. Reproduce it with:

```bash
uv run detective eval --trials 3
```

**Misleading symptoms**, 2026-12-30 (UTC), same model, 3 runs each on a local cluster.
Every pod is ready, and the report blames the wrong thing. Raw data:
[`results/local-harder-sonnet-5-6.json`](results/local-harder-sonnet-5-6.json).

| Scenario | The report blames | Actual cause | Correct | Avg turns | Avg time | Avg cost |
|---|---|---|---|---|---|---|
| rolebinding-subject | The storefront's release | RoleBinding names the wrong ServiceAccount | 3/3 | 15.7 | 18s | $0.053 |
| wrong-checkout-url | Checkout | Storefront calls the wrong port | 3/3 | 15.0 | 19s | $0.050 |
| egress-blocks-dns | Cluster DNS | NetworkPolicy blocks the storefront's lookups | 3/3 | 14.3 | 17s | $0.054 |
| service-target-port | A checkout crash | Service forwards to a port nothing listens on | 3/3 | 9.7 | 12s | $0.033 |
| renamed-setting | The payment provider | ConfigMap key was renamed | 2/3 | 17.3 | 24s | $0.061 |
| **Total** | | | **14/15** | 14.4 | 18s | $0.050 |

The miss was an "unknown" with low confidence, not a confident wrong answer. The
agent can't read ConfigMaps, by design, so it has to infer this cause from an
error that says only `'currency'` and from the Role that lets checkout read
`store-settings`. The failed run never looked at the Role. The two correct runs
did, and both said the answer was inferred.

**Two causes, a distraction, or none**, 2026-12-30 (UTC), same model, 3 runs each on
a local cluster. The agent isn't told how many faults to expect. It passes only if it
names every cause and adds no extra ones. Raw data:
[first run](results/local-causes-sonnet-5-6.json),
[corrected red herring](results/local-red-herring-corrected-sonnet-5-6.json).

| Scenario | What was broken | Correct | Avg turns | Avg time | Avg cost |
|---|---|---|---|---|---|
| two-faults | Checkout crashes, and a NetworkPolicy would block it anyway | 3/3 | 13.7 | 25s | $0.065 |
| nothing-wrong | Nothing: the alert is false | 3/3 | 27.3 | 35s | $0.087 |
| red-herring, first symptom | Wrong Service port, while an unrelated service crashes | 0/3 | 15.0 | 22s | $0.062 |
| red-herring, corrected symptom | The same | 3/3 | 14.3 | 20s | $0.059 |

The 0/3 was a badly asked question. The first symptom said "Orders are failing, and
we're getting crash alerts". All three runs found the real cause of the failing
orders, and said the crashing service only explained the alerts. Listing it was fair,
since the symptom asked about both, but the grader counted it as an extra cause. The
symptom now mentions only the orders. The app, the grader and the agent's prompt
stayed the same.

`nothing-wrong` took the most work, and its answers had low confidence. The agent
can't send a test order, so it said it had found no fault, not that orders work.

Allowing several causes, or none, changed the answer format for every scenario. So
the 15 earlier local ones were run once more each: 14 of 15
([raw data](results/local-recheck-sonnet-5-6.json)). The miss was `renamed-setting`
again, with the same "unknown" as before.

**On EKS**, 2026-12-26, same model: 9 of 9 correct, averaging 10.2 turns, 18
seconds and $0.042 per run. That is one run per scenario, not three, and these are
the same Kubernetes failures as above without `cluster-dns`, which only runs
locally. None has its cause in AWS. Raw data:
[`results/eks-sonnet-5-6.json`](results/eks-sonnet-5-6.json).

**Failures caused by AWS settings**, 2026-12-27, same model, one run each on EKS.
Raw data: [`results/eks-aws-sonnet-5-6.json`](results/eks-aws-sonnet-5-6.json).

| Scenario | What was broken | Correct | Turns | Time | Cost |
|---|---|---|---|---|---|
| external-dns-permission | ExternalDNS role can't change Route 53 records | 1/1 | 12 | 20s | $0.058 |
| irsa-trust-policy | Role's trust policy names the wrong service account | 1/1 | 10 | 19s | $0.042 |
| subnet-tags | Subnets lack the load balancer tag | 1/1 | 8 | 15s | $0.029 |
| security-group-blocked | No rule lets the load balancer reach pods | 1/1 | 9 | 15s | $0.034 |
| ecr-pull-denied | Node role can't pull from ECR | 1/1 | 10 | 18s | $0.052 |
| ebs-csi-permission | Disk driver's role has no permissions | 1/1 | 9 | 17s | $0.054 |
| missing-access-entry | Deploy role has no EKS access entry | 1/1 | 6 | 16s | $0.026 |
| **Total** | | **7/7** | 9.1 | 17s | $0.042 |

A test breaks each setting, waits for the symptom, then puts back only that
setting and checks that the symptom goes away.

### What this does and doesn't show

- The perfect scores mean those sets are too easy to show the agent's limits. The
  misleading symptoms took more turns and cost more, but only one run was wrong.
- The AWS results are one run each, so they are a first look, not a success rate.
- The failures are seeded, and all but one have a single cause. Real incidents are
  messier.
- The red herring's 3/3 came after its symptom was corrected, so give it less weight.
- The answer format has a `no_fault` category and a list for further causes. That
  tells the agent such answers are possible, though not when to expect them.
- The app is small, so there are few places for a fault to hide.
- The agent sees the category list, which narrows the answer. `service_port` and
  `config_key` were added for the harder failures, so they may have helped there.
  It isn't told which failures are being tested. For AWS answers, it is also told the four kinds
  of resource it can name: a role, security group, subnet or access entry.
- Kubernetes keeps the previous version's settings for a while after a bad
  rollout. The agent can use them, as a person would.
- The grade covers the diagnosis, not the proposed fix. As a separate check on the
  first ten scenarios, one fix for each was tried on the live app: seven were
  patches, and all seven restored it. The other three need a person.

## How it works

```mermaid
flowchart LR
    person([Person]) -- symptom --> agent[Agent<br/>Claude Agent SDK]
    agent -- diagnosis and proposed fix --> person
    agent --> tools[Read-only tools<br/>MCP server]
    tools -- reader credential --> cluster[(Kubernetes)]
    person -- types y --> apply[apply command]
    apply -- fixer credential --> cluster
    evals[Eval runner] -- breaks and resets --> cluster
    evals -- symptom --> agent
```

The sample app is two small services in a local [kind](https://kind.sigs.k8s.io)
cluster. `storefront` calls `checkout`, and `checkout` reads its settings from
the Kubernetes API.

## Guardrails

**Investigating is read-only, enforced twice.**

- *In code:* each tool builds one fixed `kubectl` command. The agent supplies
  values such as a namespace, never a flag or a command. It has no shell, file,
  or web access.
- *In the cluster:* the tools use a ServiceAccount that can only get and list.
  It can't see Secrets, or any ConfigMap except the cluster DNS config. DNS
  lookups run in one fixed pod that holds no credentials.

**Fixing needs a person.** `detective apply` shows the exact diff and waits for
someone to type `y` at a terminal. The agent has no tool that can reach it.

- It uses a separate credential that can patch a few kinds in one namespace.
- If the resource changed after the preview, the cluster rejects the patch.
- It checks the result once and reports. It never retries or tries something else.
- It applies one patch. With two faults, or an unrelated service crashing in the same
  namespace, it reports what is still broken.
- Changes to access control or cluster DNS are always left to a person. An agent
  that can edit its own permissions isn't read-only.

**AWS is read-only too.** The AWS tools make a fixed list of calls through an IAM
role that allows exactly those calls. The agent writes out an AWS fix, and a
person applies it. The scenario runner does change AWS to seed failures. It uses
your own sign-in, and stops if Terraform plans to touch anything but the settings
the scenarios break.

**Every run is capped and logged.** Turns and spend are limited, and each tool
call and its output is saved under `runs/`.

Logs, events and resource specs are sent to the Claude API. They can contain
sensitive values, so think before pointing this at a cluster you care about.

## Commands

| Command | What it does |
|---|---|
| `detective scenario list` | List the seeded failures |
| `detective scenario run NAME` | Break the app, diagnose it, grade the answer |
| `detective scenario break NAME` | Break the app without calling Claude |
| `detective scenario reset` | Make the app healthy again |
| `detective investigate "SYMPTOM"` | Diagnose the cluster as it is now |
| `detective apply [RUN]` | Review and apply the fix from a saved run |
| `detective eval` | Run and grade every scenario |
| `detective mcp` | Serve the read-only tools over MCP |

Run them with `uv run`. The default model is `claude-sonnet-5-6`; change it with
`--model` or `DETECTIVE_MODEL`.

## Development

```bash
uv run pytest                      # unit tests, plus read-only cluster checks
uv run pytest -m breaks_cluster    # break, fix and reset the live app (about 10 minutes)
./scripts/delete-cluster.sh        # remove the cluster
```

**On AWS.** This costs money for every hour the cluster exists: roughly $0.30 at
the default size, plus a little for the load balancer some scenarios create. You
need Docker, the AWS CLI and Terraform, and `aws login`.

```bash
./scripts/aws-up.sh                                  # create it and install the app
DETECTIVE_TARGET=eks uv run detective scenario list  # any command can target it
./scripts/aws-down.sh                                # delete it, every time you finish
```

The region is `us-east-2`; change it with `TF_VAR_region`.

A scenario is one YAML file in `scenarios/`: the change that breaks the app, the
symptom the agent is told, and the expected answer. The AWS ones also name a
break in `infra/eks`, chosen by the Terraform variable `failure`.

## Next

**AWS.** An EKS cluster, and failures whose cause is in IAM, Route 53, load
balancer or security group settings.

- [x] Terraform for a small cluster and a read-only IAM role (`infra/eks`)
- [x] Read-only AWS tools. They always use the read-only role, and appear only
      when the target is an EKS cluster.
- [x] The sample app running on EKS
- [x] Eval results for the existing failures on EKS (one run each)
- [x] Seven AWS failures, with eval results (one run each)
- [ ] Three runs of each on EKS

**Harder failures.**

- [x] Five misleading symptoms, with eval results (local only, three runs each)
- [x] Two independent faults at once, where fixing one doesn't restore the app
- [x] A red herring: something unrelated is failing more loudly than the real cause
- [x] Nothing is wrong: the right answer is "no fault found"
- [x] Publish those results, whatever they are
- [ ] Run the harder failures on EKS
