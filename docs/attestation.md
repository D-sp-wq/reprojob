# Signed Provenance and Attestations

`reprojob attest <out-dir>` verifies a run directory against `manifest.json` and writes a deterministic [in-toto Statement v1](https://in-toto.io/) file along with a standalone predicate file that [GitHub Artifact Attestations](https://docs.github.com/actions/security-for-github-actions/using-artifact-attestations) can sign in CI.

## Predicate Type (`#v1`)

The reprojob v1 manifest predicate type URI is:

```text
https://github.com/javadzareei/reprojob/blob/main/docs/attestation.md#v1
```

<a id="v1"></a>

### Output Files

Running `reprojob attest <out-dir>` first runs all `reprojob verify` checks (and refuses to write anything if verification fails, or under `--strict` if lock/exact-check warnings are present). When verification passes, it writes two deterministic UTF-8 JSON files (sorted keys, sorted subjects, no extra timestamps):

- `<out-dir>/attestation.intoto.json`:
  - `_type`: `"https://in-toto.io/Statement/v1"`
  - `subject`: sorted list of `{"name": "<relative-path>", "digest": {"sha256": "<hex>"}}` entries for every file in `results/` (`results/<path>`), `stdout.txt`, and `stderr.txt`.
  - `predicateType`: `https://github.com/javadzareei/reprojob/blob/main/docs/attestation.md#v1`
  - `predicate`: the manifest object plus `"manifest_sha256"` (the SHA-256 of `manifest.json` as written on disk).
- `<out-dir>/attestation.predicate.json`: the `predicate` JSON object alone, ready to pass to `actions/attest` via `predicate-path`.

### Privacy and Redaction

Because public artifact attestations expose their predicate payload, `reprojob attest` leaves host details (`interpreter`, `platform`, `machine`, `cpus`, `cpu_model`, `mem_total_mb`, `codespace`) and recorded environment variable values (`job_python_env`) out of `predicate.environment` by default, replacing them with canonical SHA-256 digests (`host_details_sha256` and `job_python_env_sha256`). Pass `--include-host-env` when you intentionally want the full unredacted `environment` object in the predicate.

## Signing in GitHub Actions

[examples/workflows/compute.yml](../examples/workflows/compute.yml) demonstrates how to sign outputs after `reprojob run` on GitHub-hosted or self-hosted runners using `actions/attest` (pinned by commit SHA) with job-level `id-token: write` and `attestations: write` permissions.

GitHub Artifact Attestations are free for public repositories; availability for private repositories depends on your GitHub plan (see [GitHub's artifact attestations documentation](https://docs.github.com/actions/security-for-github-actions/using-artifact-attestations/using-artifact-attestations-to-establish-provenance-for-builds)).

## Verifying a Downloaded Result

With the [GitHub CLI (`gh`)](https://cli.github.com/), anyone can verify a downloaded result file (`results/<file>`, `stdout.txt`, or `stderr.txt`) against the repository's signed attestations:

```bash
gh attestation verify results/summary.csv \
  --repo <owner>/<repo> \
  --predicate-type https://github.com/javadzareei/reprojob/blob/main/docs/attestation.md#v1
```

(`--predicate-type` is required because `gh attestation verify` defaults to SLSA provenance `https://slsa.dev/provenance/v1`.)

### What Verification Proves — and What It Does Not

- **What it proves**: the exact file bytes matched a signed attestation created by a GitHub Actions workflow in `<owner>/<repo>` at the recorded commit, with the recorded manifest predicate (`manifest_sha256`, environment hashes/versions, input digests, and exit code).
- **What it does not prove**: that the compute job's code was bug-free or scientifically valid, or that external inputs were trustworthy.
