# Feedback-driven harness improvement

The Console can send selected feedback to a project-scoped AI worker. One job
collects distinct originating traces, available query and retrieval evidence,
and published rule context. Review the diagnosis, evidence gaps, rule diff,
and suggested regression cases under **Issues & feedback → AI improvement**.
Suggested cases state expected behavior for review. Verified oracles belong in
the Evaluation Center.

If an administrator has already confirmed the business definition, enter it
and its source with the selected feedback. The worker receives this basis
separately from user observations. Unresolved conditions stay in the diagnosis
for review. The candidate rule body describes the behavior to test.

Core owns job state and validates proposal scope. A rule change requires a
missing-guidance diagnosis and usable evidence from the current baseline. The
worker may propose a new rule or a replacement for one complete published rule
included in its inputs. Temporary job inputs expire after one day and are
removed after completion. A worker receives only leased input from its
authorized project.

The independent runner contains the diagnosis command. Give a managed service
account only the project's evolution:worker tool permission and supply its key
as `SEMARAIL_EVOLUTION_WORKER_TOKEN` on the worker host. Clone the
[companion runner repository](https://github.com/hejielijob-commits/semarail-eval-runner)
with repository access and install the package with Python 3.11+.

~~~powershell
git clone https://github.com/hejielijob-commits/semarail-eval-runner.git
python -m pip install "./semarail-eval-runner[postgres]"
~~~

Run the diagnosis worker on the trusted host.

~~~text
semarail-evolution-worker --core-url <core-url> --model <model>
~~~

Use --once to handle one job. The model receives the evidence envelope with a
typed output schema. Core credentials stay in the parent process. Use --check
to verify the configured model with synthetic input before it claims a job.

## Replay and publish

Run an isolated test project backed by an approved test dataset. The source
Core and the test Core must use the same control database and organization, with
different project names and separate semantic project directories and state
directories. Copy the published semantic assets to the test project, change its
project name in wren_project.yml, and publish its baseline. The test project
must enable Evaluation Center's test-data-only setting.

Configure the Evaluation Center's existing runner, dataset/scorer binding and
published suite and profile in the test project. Mark every suite case with one
of evolution-original, evolution-variant, or evolution-protection. Include at
least one permission-denial case under evolution-protection. Independently
review reference SQL or assertions before publishing the suite.

Use a managed replay account with console:admin on the isolated test project
and evolution:replay on the source project. Set SEMARAIL_EVOLUTION_REPLAY_TOKEN
on the trusted replay host. The replay host acquires no source publish permission.

~~~text
semarail-evolution-replay --test-core-url <test-core-url> --source-project <source-project> --suite-id <suite-id> --profile-id <profile-id>
~~~

The runner schedules the baseline, applies the candidate only to the isolated
project, reruns the exact suite/profile, compares Core-scored attempts, and
restores the test baseline. Resume the same command after an observation
interruption. Run requests use stable identifiers so the replay reuses the
existing schedules. When the source publishes a previously validated candidate,
the replay host can activate its retained counterpart as the next test baseline.
An independently changed test project requires a fresh mirror.

The proposal in the source Console displays the pair and the per-case results.
A passing pair requires a reproduced and repaired original failure, passing
variants, previously passing protection cases that remain correct, and stable
data, policy, evaluator and model settings. An administrator can then publish
the reviewed rule. Core requires the source publication and draft to match the
proposal baseline. The job links the source feedback, tested candidate,
evaluation runs, published version and previous version for rollback.

## Optional automatic grouping

Enable automatic grouping in the AI improvement panel after verifying the first
replay. Choose how many independent cases are required. The diagnosis worker
checks for new eligible groups when its queue is empty. Core groups classified
knowledge-gap corrections within one project and one published revision. A
group needs distinct questions and traces with the same datasource, observed
models, aggregation expressions and expected correction. Known duplicates and
feedback already used by a diagnosis are skipped.

## Model endpoint and acceptance

The diagnosis worker can alternatively use a trusted Chat Completions endpoint
that supports strict structured output. Supply the endpoint as --model-api-url
and its dedicated credential through SEMARAIL_EVOLUTION_MODEL_TOKEN, or use
--model-token-env to select a different variable. The model credential is
separate from the Core worker credential and stays on the worker host.

Use examples/evaluation/hr-evolution-suite.json as a starting suite for the
headcount workflow. Adapt its test-dataset and role IDs to the approved test
project. With the runner and Core's source dependencies installed in the
same Python environment, run the Windows PostgreSQL 17 fixture from the Core
checkout.

~~~powershell
python scripts/acceptance-evolution-local.py
~~~

The script exercises authenticated MCP queries, fixture model responses, a
paired evaluation, test restoration, and source publication in a temporary
workspace. Supply --model to exercise
a live model for diagnosis with the same synthetic data. Add --live-replay to
use the same live model to generate SQL from the baseline and candidate rules
before Core executes and scores each query.
