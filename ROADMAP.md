# Reprojob roadmap

See the [planned milestones](docs/ROADMAP.md) for longer-term work.

<!-- status:start -->
## Current status

Last reviewed: 2026-12-17. This section lists the open issues and pull requests on that date, so you can see what is known, what is being worked on and where help is welcome. The issue tracker is always more current: [open issues](https://github.com/javadzareei/reprojob/issues), [good first issues](https://github.com/javadzareei/reprojob/issues?q=is%3Aopen+is%3Aissue+label%3A%22good+first+issue%22), [help wanted](https://github.com/javadzareei/reprojob/issues?q=is%3Aopen+is%3Aissue+label%3A%22help+wanted%22).

### In progress

Pull requests under review or being revised:

- [#22](https://github.com/javadzareei/reprojob/pull/22) Explain Windows fetch lock failures and include the lock path
- [#24](https://github.com/javadzareei/reprojob/pull/24) fix(fetch): include git stderr in errors and add timeouts to git calls
- [#37](https://github.com/javadzareei/reprojob/pull/37) fix(kaggle): verify pre-submit output hashes and record mounted dataset versions

### Known problems

Confirmed bugs. A fix is welcome for any of them; comment on the issue first so two people do not do the same work.

- [#8](https://github.com/javadzareei/reprojob/issues/8) A second submit of the same job overwrites the first receipt
- [#15](https://github.com/javadzareei/reprojob/issues/15) Failed collect blocks the next collect; build writes into a populated folder
- [#18](https://github.com/javadzareei/reprojob/issues/18) Windows fetch lock gives up after about 10 seconds with a bare OSError (good first issue) - pull request #22 open
- [#20](https://github.com/javadzareei/reprojob/issues/20) git fetch errors lose git's stderr, and git calls have no timeout (good first issue) - pull request #24 open
- [#23](https://github.com/javadzareei/reprojob/issues/23) Kaggle verify trusts a manifest the kernel wrote (help wanted) - pull request #37 open

### Good first issues

Small, self-contained tasks with acceptance criteria, suitable for a first contribution.

- [#2](https://github.com/javadzareei/reprojob/issues/2) Verify wheels and source archives in CI
- [#3](https://github.com/javadzareei/reprojob/issues/3) Pin actions in the example workflow templates (documentation)
- [#4](https://github.com/javadzareei/reprojob/issues/4) Add read-only data mounts
- [#5](https://github.com/javadzareei/reprojob/issues/5) Add a strict reproducibility mode
- [#7](https://github.com/javadzareei/reprojob/issues/7) Optional extras have no version floor
- [#10](https://github.com/javadzareei/reprojob/issues/10) Snapshot ignores empty directories
- [#34](https://github.com/javadzareei/reprojob/issues/34) Move CI off GitHub Actions that target the deprecated Node.js 20 (help wanted)

### Help wanted

Larger tasks where outside help is especially welcome.

- [#19](https://github.com/javadzareei/reprojob/issues/19) Receipt provenance that links input hashes across tools

### Other planned improvements

Accepted ideas and maintenance work that is not scheduled yet.

- [#9](https://github.com/javadzareei/reprojob/issues/9) Exit codes collide with config errors and the job's own codes
- [#11](https://github.com/javadzareei/reprojob/issues/11) Timeout kills with SIGKILL and no SIGTERM grace period
- [#36](https://github.com/javadzareei/reprojob/issues/36) Pin the PyPI publish action in release.yml to a commit SHA

<!-- status:end -->

## Good first issues

1. **Record remote Kaggle input versions**  
   Capture versions and digests of attached datasets and models when the provider exposes them.  
   Save them with the submission receipt and document how to interpret missing values.
2. **Add read-only data mounts**  
   Offer a mount mode that prevents job scripts from accidentally editing fetched files.  
   Test that a job cannot overwrite shared input and a subsequent run reads the same bytes.
3. **Add a strict reproducibility mode**  
   Add an opt-in flag for CI to require a matching runtime and dependency lock.  
   Give lock mismatch a distinct outcome from failed exact checks and process errors.
4. **Pin actions in the example workflow templates**  
   Pin each reusable action to a full commit SHA.  
   Document protected refs and the trust assumptions for self-hosted runners.
5. **Reduce credential exposure in jobs and artifacts**  
   Add an allowlist for the job environment and redact sensitive artifact metadata.  
   Add an OIDC-only publishing mode that requires successful token exchange.
6. **Verify wheels and source archives in CI**  
   Build both distributions and install each into a fresh virtual environment.  
   Run CLI smoke checks against both installations.
7. **Document provider compatibility and dataset rights**  
   List the supported SDK versions and provider capabilities that affect reproducibility.  
   Document licence, provenance, and approval requirements before transferring data.
