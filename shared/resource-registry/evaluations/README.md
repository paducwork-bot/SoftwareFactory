# Agent skill source pilot

Entry point: `scripts/prepare-agent-skill-trial.py` from the SoftwareFactory root.

```bash
source /Volumes/WD_BLACK/System/Scripts/wd_black_env.sh
python3 -B scripts/prepare-agent-skill-trial.py
python3 -B scripts/prepare-agent-skill-trial.py --fetch
python3 -B -m unittest discover -s scripts -p test_agent_skill_trial.py -v
```

Without `--fetch`, only select unused registry entries and write an offline report.
With `--fetch`, read public GitHub metadata and selected source text pinned to a commit.
No installation, repository scripts, hooks, or agent instructions are executed.
Run folders are unique and contain the input profile, report, metadata and hashed source evidence.
Only the four configured resources are intended for this pilot. An unconfigured resource
needs a skill-path profile before meaningful structural evaluation.

Latest reviewed pilot: [review](agent-skills-20261128T091538Z-a6a6bad0/review.md).
Machine-readable observations: [report](agent-skills-20261128T091538Z-a6a6bad0/report.json).
Behavioral benchmark status: [benchmark-report](../../../sandbox/resource-benchmark/benchmark-report.md).

New Codex/Claude-compatible candidates: [agent-skill-candidates-20261129.json](agent-skill-candidates-20261129.json).

`structural_pass` means the selected SKILL.md passed a narrow text smoke check.
It does not establish full YAML validity, safety, execution compatibility or usefulness.
`needs_review` is not a repository failure. `collection_error` is an infrastructure/collector result.
No result from this stage is eligible for automatic recommendations or registry promotion.

The profile records behavioral benchmark proposals. Those runs, weekly scheduling,
dashboard integration and automatic promotion are not implemented by this pilot.
