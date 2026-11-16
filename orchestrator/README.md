# Run WorkflowArena

First prepare and verify the dataset using the root README, load the media images if needed, and install the [harness dependencies and pinned CLIs](../harness/README.md).

## Main experiment

The main agent can edit the task workspace directly, delegate through Workflow, or combine both. Workers use the main agent's model, harness and effort. The runner always uses the task's 14,400-second budget and a concurrency cap of 16.

```sh
python3 -B orchestrator/run.py \
  --task WFA-OPS-001 \
  --model gpt-6-astra --harness codex --effort high \
  --provider-config ../provider.local.json \
  --output ../workflowarena-runs/ops001-astra-high
```

`--prepare-only` builds the task and worker images and creates the clean workspace without calling a model. Use a fresh output directory for the subsequent full run. `--mode single` disables Workflow delegation. `--skip-evaluation` saves execution outputs without invoking a verifier.

The task adapter verifies the released solver/evaluator bytes, assembles an ignored private snapshot, builds the solver image from `environment/` only, and creates a fresh Git workspace. Task-specific library installation directories and warmed compiler caches are copied into fresh writable mounts for each trial. Verifiers remain outside the solver mounts. Grading begins only after managed model containers have stopped; shared-verifier tasks then receive `/tests`, while separate-verifier tasks receive only the declared artifacts.

For content and 3D grading, set `WORKFLOWARENA_JUDGE_CONFIG` to an external JSON file following [media judge setup](../evaluation/runtime/media/README.md). It is mounted only in the verifier. These verifiers use a public Docker network to reach Gemini; model worker networks remain restricted to their broker relay. Missing judge credentials or evaluator failures produce errors, not zero scores. The native reward and detailed acceptance fields are retained; continuous score alone is not a resolved flag.

## Workflow transfer

Use `--prepare-only` to obtain a clean initial workspace and worker image for the chosen task. Pass the printed task instruction, prepared workspace and the pinned `worker_image_id` from `prepared/environment.json` to the generator:

```sh
python3 -B harness/scripts/generate_workflows.py \
  --task-id WFA-OPS-001 --instruction ../prepared-run/instruction.md \
  --repo ../prepared-run/prepared/workspace --planner-image sha256:YOUR_PREPARED_IMAGE_ID \
  --model claude-opus-5-5 --harness claude-code --reasoning-effort max \
  --provider-config ../source-provider.local.json \
  --run-id transfer-static --trial-timeout 14400 --no-dynamic-workflow
```

The source sees only the instruction and a read-only initial workspace. The generator writes a new artifact under `harness/workflows/generated/WFA-OPS-001/transfer-static/` and its input/budget record under ignored `harness/runs/`. Both are required for execution. Generated records are local outputs, not files shipped with this repository.

Execute that frozen artifact in a fresh workspace with the weaker model:

```sh
python3 -B orchestrator/run.py \
  --task WFA-OPS-001 --model gpt-6-luna --harness codex --effort max \
  --provider-config ../executor-provider.local.json --mode static \
  --workflow-artifact harness/workflows/generated/WFA-OPS-001/transfer-static \
  --output ../workflowarena-runs/transfer-static
```

For dynamic transfer, generate with `--dynamic-workflow`, then execute with `--mode dynamic --source-provider-config ../source-provider.local.json`. The author can revise Workflows using worker feedback but cannot edit the task workspace. Generation time is deducted from the same total execution budget. Source and executor identities are checked against the frozen artifact.
