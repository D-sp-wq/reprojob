# Signed Provenance and Attestations

`reprojob attest <out-dir>` verifies a run directory against `manifest.json` and writes a deterministic [in-toto Statement v1](https://in-toto.io/) file along with a standalone predicate file that [GitHub Artifact Attestations](https://docs.github.com/actions/security-for-github-actions/using-artifact-attestations) can sign in CI.

## Predicate Type (`#v1`)

The reprojob v1 manifest predicate type URI is:

```text
https://github.com/javadzareei/reprojob/blob/main/docs/attestation.md#v1
```

<a id="v1"></a>

### Output Files

Running `reprojob attest <out-dir>` first runs all `reprojob verify` checks (and refuses to write anything if verification fails, if `manifest.json` records a `post_run_error`, or under `--strict` if lock/exact-check warnings are present). When verification passes, it writes two deterministic UTF-8 JSON files (sorted keys, sorted subjects, no extra timestamps):

- `<out-dir>/attestation.intoto.json`:
  - `_type`: `"https://in-toto.io/Statement/v1"`
  - `subject`: sorted list of `{"name": "<relative-path>", "digest": {"sha256": "<hex>"}}` entries for every file in `results/` (`results/<path>`), `stdout.txt`, and `stderr.txt`.
  - `predicateType`: `https://github.com/javadzareei/reprojob/blob/main/docs/attestation.md#v1`
  - `predicate`: the manifest object plus `"manifest_sha256"` (the SHA-256 of `manifest.json` as written on disk).
- `<out-dir>/attestation.predicate.json`: the `predicate` JSON object alone, ready to pass to `actions/attest` via `predicate-path`.

### Privacy and Redaction

Because public artifact attestations expose their predicate payload, `reprojob attest` leaves host details and recorded values out of the predicate by default:

- `environment` host fields (`interpreter`, `platform`, `machine`, `cpus`, `cpu_model`, `mem_total_mb`, `codespace`) are replaced with `host_details_sha256`.
- `environment.job_python_env` is replaced with `job_python_env_sha256`.
- `command` is the command of the job file, so `"{python}"` stays in place of the interpreter's path. A manifest without a job file's command gets `command_sha256` instead.
- `result_symlinks[].target` entries are replaced with `target_sha256`.
- `expected_sha256.<file>.got` is only `"symlink"` when the job left a link in place of an expected file.
- `job_spec` comes from the committed job specification file and is published as-is, with its `command` and `env` (never store secrets in job `env`).

Pass `--include-host-env` when you intentionally want the full unredacted host details, `command`, `result_symlinks` targets, and `job_python_env` values in the predicate.

## Signing in GitHub Actions

[examples/workflows/compute.yml](../examples/workflows/compute.yml) demonstrates how to opt in (`attest: true`) to signing outputs after `reprojob run` on GitHub-hosted or self-hosted runners using `actions/attest` (pinned by commit SHA) with job-level `id-token: write` and `attestations: write` permissions.

With `subject-path`, `actions/attest` records only the base file name (for example `summary.csv`) while `attestation.intoto.json` records `results/summary.csv`; `gh attestation verify` compares the file's SHA-256 digest, so verification works either way.

GitHub Artifact Attestations are free for public repositories; in private repositories they are available only on GitHub Enterprise Cloud (see [GitHub's artifact attestations documentation](https://docs.github.com/en/actions/how-tos/secure-your-work/use-artifact-attestations/use-artifact-attestations)).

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
