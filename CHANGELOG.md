# 1.16.1

- scripts/publish-template.sh: `SKIP_IF_PUBLISHED=1` reuses an already-published template instead of uploading when the public copy (read anonymously) is byte-identical to the fresh synth. `marketplace-submit` runs with the prod profile, which cannot write to the artifacts bucket (it lives in the dev account); older scripts ignored the failed upload, and 1.16.0 correctly stopped on it. Publish with the dev profile first (UPGRADE.md 6.1.1), then submit. A changed or missing template is still uploaded, and an upload failure still fails the script. Tests added.

# 1.16.0

- packer_provisioning_scripts/debian_13_postinstall.sh: purge qemu. The Debian 13 EC2 image carries `qemu-utils` only as a dependency of `cloud-image-utils` (via `cloud-utils`, which `cloud-initramfs-growroot` depends on), and it shows up in vulnerability scans. The script now purges every installed `qemu*` package plus `cloud-image-utils`, `cloud-utils` and `cloud-initramfs-growroot` (only those that are installed, so it is a no-op otherwise), before the existing `autoremove` drops their now-unneeded dependencies (`genisoimage`, `initramfs-tools` if nothing else needs it, ...). `cloud-init` and `cloud-guest-utils` stay, so root partition growth still works (cloud-init's growpart module). The build fails if apt would remove either of those or a qemu package is still installed afterwards. Patterns pick this up by raising `SCRIPT_VERSION` in `packer/debian_13_appinstall.sh` to the release that contains it.
- scripts/publish-template.sh, scripts/publish-diagram.sh: canonical copies of the devenv image's `/scripts` publish scripts, now with tests (the devenv copies must match; `test_devenv_copy_matches` checks a sibling devenv checkout). Fixes `publish-template.sh` uploading an empty template and reporting success: it had no `set -e`, ignored `cdk synth`'s exit status (the `>` redirect had already truncated `dist/template.yaml`) and ended with an `echo`, so `make publish` and `make marketplace-submit` exited 0 and the submission could reference an empty `template.yaml`. The script now runs with `set -euo pipefail`, synthesizes to a temporary file, and uploads nothing unless `cdk synth` succeeds and the output passes `cfn_template_check.py`; the checked file then replaces `dist/template.yaml` (a failed synth leaves the old one). It also fails on an empty version (`git describe` failing, e.g. on git's `safe.directory` check, which it now passes), an unparseable `marketplace_config.yaml` (it used to fall back to the default bucket silently), zero or several `cdk/*/*_stack.py` when `template_pattern` is unset, and a failed `aws s3 cp`. `REQUIRE_PARAMETERS` (space-separated) makes the check require those template parameters. `publish-diagram.sh` gets the same treatment and refuses a missing, empty or non-PNG `diagram.png`. `CODE_DIR` (default `/code`) sets the pattern repo root.
- scripts/cfn_template_check.py: new. `cfn_template_check.py <file> [--require-parameter NAME]` exits 1 unless the file is non-empty, parses as YAML/JSON (CloudFormation short-form tags allowed), and has a non-empty `Resources` mapping whose resources all have a `Type`.
- Tests: scripts/tests/test_cfn_template_check.py and test_publish_scripts.py (stub `cdk`, `aws` and `git` on `PATH`; no AWS calls).
- UPGRADE.md: Phase 6.1.1 and 6.2 describe the new failure behaviour and the devenv image that has it; known upstream issue 7; corrected the stale note that `template_bucket` is ignored (fixed in devenv `:2.8.3`).

# 1.15.0

- scripts/log_leak_check.py: plain-text whole-file secrets. New `--extra-text GLOB`, and under `/opt/oe/patterns` a `*.txt` file is read automatically when its stem (with `-` as `_`) is a secret key name, so Drupal's `hash_salt` in `salt.txt` (written without a newline) is found, while `hostname.txt`, `secret-arn.txt` and `*-secret-name.txt` are not. The whole file, less trailing CR/LF, is one value (label `<file>:(file)`); a multi-line file gives one value per line (`<file>:#<line>`), since logs are matched line by line. Values must pass the usual filter (8+ characters, not an AWS access key ID). PEM `-----BEGIN/END ...-----` armour lines are skipped, since only the body is secret. Values are never printed.

# 1.14.0

- scripts/log_leak_check.py: YAML secrets files. New `--extra-yaml GLOB`, and Discourse's `/var/discourse/containers/app.yml` (DB, S3 and SMTP credentials under `env:`) is read automatically. YAML is parsed with `yaml.safe_load` and walked like JSON (secret key names, parents' names inherited, values of 8+ characters). The on-instance program uses PyYAML, which cloud-init installs on every pattern AMI; if it is missing, the file is reported UNCHECKED and the result is INCOMPLETE, never CLEAN.

# 1.13.0

- scripts/log_leak_check.py: new post-deploy gate that fails when a stack's secrets are in the logs it ships to CloudWatch (the Discourse launcher's `docker run -e PASSWORD=...` trace in `cloud-init-output.log` and PeerTube's `User password: ...` were both shipped). `log_leak_check.py --stack <name> [--region]` finds the stack's running ASG instances and runs `scripts/log_leak_check_remote.py` on them with SSM Run Command (`AWS-RunShellScript`, `python3` from stdin). On the instance it takes secret-looking string values (8+ characters; not `access_key_id` or public keys) from the JSON files under `/opt/oe/patterns/`, from `/etc/zulip/zulip-secrets.conf` when present, and from `--extra-json` / `--extra-ini` files, then counts the lines containing each value (raw, URL-encoded, JSON-escaped) in every file the CloudWatch agent config collects, with the entry's include/exclude filters and multi-line grouping emulated, in rotated copies of those files, and in `docker logs` of awslogs-driver containers. The boot journal is reported as information only. Secret values never leave the instance and are never printed: the operator side never calls Secrets Manager, the program prints only key names, paths and counts, redacts any value from its own output, reports exceptions by type name only, and the operator drops any output line outside the program's format. The script also warns about stack log streams no checked instance accounts for (e.g. a replaced instance). Exit 0 clean, 1 leak, 2 could not check. The instance role cannot read CloudWatch Logs (`logs:FilterLogEvents`), so there is no direct query of the log groups; see README. Tests in scripts/tests/test_log_leak_check.py and test_log_leak_check_remote.py.
- scripts/log_leak_check.py (review fixes): stack log streams no checked instance accounts for now exit 2, not a warning. Exit 1 needs a `SHIPPED` line or a LEAK summary (python3 also exits 1 on errors). The program prints SUMMARY/SHIPPED/UNCHECKED first, lists only files with hits, keeps its output under SSM's 24,000-character stdout limit and ends with `END`; output without `END` is INCOMPLETE. New `--extra-env` for KEY=VALUE files (quotes, `export`, comments), `/opt/onyx/.env` read automatically, and awslogs streams derived from the Docker `tag` template (Onyx's `${INSTANCE_ID}-{{.Name}}`). AWS access key ID values are never candidates (Zulip's `s3_key`). Key names: camelCase, `pwd`, `jwt`, `dsn`, secret parent keys pass to their children, `*_id` excluded; label keys that are not secret names are shown by position. Encodings: lower-case percent, form, PHP `\/` and Go `\u0026`-style JSON. Filter emulation strips line endings first, compiles with `re.ASCII`, rejects regex syntax that means something else in Go RE2, and marks entries with filters plus `multi_line_start_pattern` UNCHECKED. Agent fidelity: logs-level `log_stream_name` default, `{ip_address}` and `{local_hostname}` from IMDS, per-entry `encoding`, dotfiles and `**` in globs, rotated copies when the live file is gone. Docker containers are inspected one at a time, and a full dual-logging cache makes the container UNCHECKED. A malformed collect_list entry is UNCHECKED instead of stopping the scan, and a failure after scanning keeps the findings.
- UPGRADE.md: new required step 4.1.1 runs the leak check against the dev stack (again after manual verification); it must exit 0 before the prod AMI is built (Phase 6 prerequisite). Phase 8.3 requires it against any module-deployed stack that is up in the test account.

# 1.12.0

- packer_provisioning_scripts/ubuntu_2204_2404_preinstall.sh: run `apt-get full-upgrade` instead of `apt-get upgrade`. A new kernel ABI is a new package (`linux-image-<ver>-aws`), so plain `upgrade` held it back along with the `linux-aws` metapackages, and Ubuntu AMIs shipped the source AMI's old kernel (the Pixelfed 2.2.1 AMI's Inspector scan had about 3000 fixable HIGH/CRITICAL `linux-*` findings). Conffile changes keep the existing file (`--force-confdef --force-confold`) and the upgrade waits up to 10 minutes for the dpkg lock.
- packer_provisioning_scripts/ubuntu_2204_2404_postinstall.sh: purge superseded kernels, as the Debian 13 script does. `autoremove` always keeps the running (build-time) kernel, so the old kernel would otherwise stay in the AMI. Every installed `linux-*` package named for an ABI version other than the newest (by `sort -V`) is purged: image, unsigned image, modules, modules-extra, headers, tools and the `linux-aws[-<series>]-headers/tools` packages. The newest version must be the one the `linux-image-aws` metapackage depends on, or the build fails; the metapackages are never purged. Does nothing when `linux-image-aws` is not installed (e.g. in Docker). Runs non-interactively (`linux-check-removal` skips its running-kernel prompt with `DEBIAN_FRONTEND=noninteractive`), and the kernel postrm hooks rerun `update-grub`, so GRUB and `/boot` keep only the new kernel. The script also gains a `#!/bin/bash` line; it still does not stop on errors in general, but a failed kernel purge now exits 1.
- UPGRADE.md: note that `linux-*` BLOCKs in an Ubuntu AMI scan mean the pattern uses provisioning scripts older than 1.12.0.

# 1.11.0

- Updating UPGRADE.md to include step to build AMI in dev account for taskcat after successful release
- packer_provisioning_scripts/debian_13_preinstall.sh and debian_13_postinstall.sh: new provisioning scripts for Debian 13 (trixie) based AMIs. Debian provides free security updates for its full package set, where Ubuntu LTS gates many universe CVE fixes behind Ubuntu Pro. Same options as the Ubuntu preinstall (`--install-code-deploy-agent`, `--install-efs-utils`, `--use-graviton`), and both scripts fail on any error (`-e`). The preinstall runs `apt-get full-upgrade`, installs rsyslog, cron and logrotate (the Debian cloud AMI has none of them), the CloudFormation helper scripts in a venv, AWS CLI v2, the CloudWatch, SSM and CodeDeploy v2 agents and, optionally, efs-utils built from source; it uses `--no-install-recommends` and purges build-only packages afterwards to keep the vulnerability-scan surface small. The postinstall hardens sshd, purges superseded kernels, and clears the build host's identity and logs (SSM registration, SSH host keys, `authorized_keys`, `/etc/machine-id`, `/etc/hostname` so cloud-init sets the instance's own hostname at first boot, journal, syslog, caches).
- scripts/ami_scan.py: new pre-submission CVE gate. Runs an Amazon Inspector on-demand AMI scan and exits 0 (pass), 1 (BLOCK: fixable HIGH/CRITICAL finding in an OS package) or 2 (the scan could not run). Fixable findings in app-bundled files are listed as REVIEW and do not block; `--block-all-paths` makes them block too. Needs boto3/botocore 1.45 or newer.
- UPGRADE.md: new step 3.1.1 "Scan the AMI" and a matching prod-AMI scan prerequisite in Phase 6; `*_appinstall.sh` file names generalised for Debian-based patterns; UBUNTU and DEBIAN OS metadata examples; every Marketplace version needs a new AMI ID (`DUPLICATE_AMI_ID`).

# 1.10.3

- packer_provisioning_scripts/ubuntu_2204_2404_preinstall.sh: third and (hopefully) final piece of the `--install-efs-utils` chain — `aws-lc-fips-sys`'s CMake build invokes Go for the FIPS-validation toolchain (`aws-lc/cmake/go.cmake`), so add `golang-go` to the apt install line alongside `cmake`. Note: pattern repos that consume this also need to ensure their packer appinstall script has `set -eux` as an explicit command (not just in the shebang), since packer's `execute_command` typically runs `bash <path>` which treats the shebang as a comment and silently ignores errors from this preinstall script.

# 1.10.2

- packer_provisioning_scripts/ubuntu_2204_2404_preinstall.sh: complete the `--install-efs-utils` fix from 1.10.1. With rustup's modern cargo now in PATH, `cargo build` got further but failed on a missing `cmake` (efs-utils' transitive dep `aws-lc-fips-sys` builds C bindings via CMake). Add `cmake` to the apt install line. Also add an explicit `ls .../amazon-efs-utils*.deb` check after `build-deb.sh` and `exit 1` if the .deb wasn't produced — `build-deb.sh` has historically swallowed cargo failures, letting the AMI build continue and ship without `mount.efs`. Future missing-deps will now fail loudly at the right step instead of silently breaking EFS mount at instance boot.

# 1.10.1

- packer_provisioning_scripts/ubuntu_2204_2404_preinstall.sh: fix `--install-efs-utils` failure on current upstream `aws/efs-utils`. The script previously installed rustup but then `source /root/.bashrc` (wrong file under `sudo -E` where `$HOME=/home/ubuntu`) and apt-installed `rustc cargo`, which shadowed rustup's modern toolchain. apt's cargo on Ubuntu 22.04 cannot parse efs-utils' Cargo.lock (lockfile version 4 requires recent cargo), so `build-deb.sh` failed silently and `amazon-efs-utils*deb` was never produced. Patterns using `--install-efs-utils` (WordPress, Drupal, others) shipped AMIs without `mount.efs`, breaking EFS mount at instance boot. Fix: drop the `rustc cargo` apt install and the `source /root/.bashrc`, and explicitly add `$HOME/.cargo/bin` and `/root/.cargo/bin` to `$PATH` so rustup's cargo wins regardless of which directory it landed in.

# 1.10.0

- scripts/marketplace_reprice.py: new tool that flattens an Offer's UsageBasedPricingTerm to a single per-hour price (per-pattern config), then submits an UpdatePricingTerms change set against the Offer@1.0 entity. Companion to marketplace_rebrand.py — same fetch-via-Makefile pattern. Reads `flat_price` (and optional `offer_id`) from marketplace_config.yaml. `--dry-run` prints the change-set JSON; stderr reports before/after price range and direction (raises/lowers/spans/no-op) so an unintended price increase is visible at a glance. Auto-discovers offers via list-entities by ProductId; honors `offer_id` config or `--offer-id` flag for products with multiple offers. Accompanying lib at scripts/marketplace_reprice_lib.py with pytest unit tests at scripts/tests/test_marketplace_reprice_lib.py.

# 1.9.5

- scripts/marketplace_rebrand.py: fix change-type misuse — the AWS Marketplace Catalog API does not support `ChangeType=UpdateLogo` for `AmiProduct@1.0`. LogoUrl is now passed as a field inside `UpdateInformation.DetailsDocument`. The script now reads `logo_url` (a public HTTPS URL) from marketplace_config.yaml instead of a local logo file path.

# 1.9.4

- scripts/marketplace_rebrand.py: new tool for FOSSonCloud rebrand — submits UpdateInformation + UpdateLogo change sets to the AWS Marketplace Catalog API driven by a `product_info:` block in the pattern repo's marketplace_config.yaml. Supports `--dry-run` for previewing change sets without AWS calls. Accompanying lib at scripts/marketplace_rebrand_lib.py with pytest unit tests at scripts/tests/test_marketplace_rebrand_lib.py.

# 1.9.3

- UPGRADE.md: added Phase 0 "Brand alignment check" — first-upgrade checklist to confirm pattern repo + live AWS Marketplace product use the "`<App> on AWS by FOSSonCloud`" style consistently.
- UPGRADE.md: restructured to 9 phases — split out "Phase 8: Upgrade the companion Terraform module" and "Phase 9: Generate marketing materials" as their own phases. Previously Phase 8 was a subsection (7.3) of Finalize release; marketing generation wasn't in the doc.
- UPGRADE.md: added Phase 2.3 note about `--break-system-packages` for pip3 install (Dockerfile must include this when bumping from devenv `<2.7.0` to `>=2.7.0` — Ubuntu 24.04 / PEP 668).
- UPGRADE.md: added Phase 2.4 recommendation to bump `aws-cdk-lib` and `oe-patterns-cdk-common` together, with a warning about Aurora 15.4→15.13 and Redis 6.2→7.0 migrations that come with `cdk-common 4.3.0+`.

# 1.9.2

- UPGRADE.md: added Phase 2.3.1 covering the versioned AMI parameter suffix convention (`NEXT_RELEASE_PREFIX`, `ami_id_param_name_suffix` on Asg, Makefile `AsgAmiIdvXXX` deploy param). Required for all patterns going forward; documents both "introduce new" and "bump existing" flows.
- UPGRADE.md: restructured Phase 3 to reflect dev-AMI-first workflow (previously had dev AMI as optional Phase 7.2). Phase 3 now builds dev AMI for testing; prod AMI build is Phase 6 prerequisite. Phase 7.2 restores dev AMI reference on develop branch post-release.
- UPGRADE.md: Phase 6 Prerequisites clarified — both UUID and `prod-*` product_id formats are supported.
- UPGRADE.md: restructured Phase 4 integration-test to canonical five-step flow: `make deploy` → `make test-integration` (playwright) → manual verification → `make destroy` → `make test-main` (taskcat). Notes patterns without `test/integration/` need to add basic playwright tests.

# 1.9.1

- UPGRADE.md: added Phase 4.1 callouts for (a) hardcoded stale VPC IDs in some older Makefile `deploy` targets (discourse had this) and (b) mandatory stack deletion after `CREATE_FAILED`/`ROLLBACK_COMPLETE` before retrying CDK deploy.
- UPGRADE.md: added new Phase 0 pointing to pattern-specific CLAUDE.md notes. Discourse CLAUDE.md now documents the two-place `discourse/base` pin (packer git checkout + docker pull in ubuntu_2404_appinstall.sh) and 40GB root volume minimum. Empirically confirmed that adding `base_image:` to `app.yml`'s top level causes launcher to fail with YAML syntax error, so the canonical fix is to pin `discourse_docker` commit + matching `docker pull`.
- Discourse CLAUDE.md: removed the legacy `web.ssl.template.yml` line-number sed (no longer needed — ALB uses HTTPS health checks so the HTTP redirect doesn't affect /srv/status; and upstream's nginx-outlets refactor in PR #959 moved the target lines so the sed corrupted YAML).
- `common.mk`: `destroy` target now passes `--force` to `cdk destroy` so it doesn't hang waiting for a confirmation prompt in non-TTY contexts (CI, backgrounded make).

# 1.9.0

- Updated UPGRADE.md

# 1.8.0

- Added `UPGRADE.md` — end-to-end upstream-version upgrade workflow for pattern repos.

# 1.7.5

* fixing ubuntu 24.04 pip

# 1.7.4

* fixing pip install commands

# 1.7.3

* update pip install commands

# 1.7.2

* add make clean-cdk and updated cdk related actions

# 1.7.1

* Save logs for AMI builds

# 1.7.0

* Adding session command for SSM Session
* Adding integration testing Make targets (test-integration, test-integration-ui, test-integration-all)

# 1.6.2

* Adding publish-diagram Make command

# 1.6.1

* Fix cfn bootstrap issue via pip upgrade

# 1.6.0

* Adding Ubuntu 24.04 support
* Dropping Ubuntu 20.04 support
* Adding plf-skip-pricing Make command
* Adding plf-skip-region Make command
* Adding plf-skip-pricing-and-region Make command

# 1.5.1

* Upgrading to Docker Compose V2

# 1.5.0

* Adding cargo to fix efs-utils install

# 1.4.0

* Integrating graviton preinstall script with main preinstall script

# 1.3.0

* Adding Ubuntu 20.04 preinstall
* Adding Ubuntu 20.04 support to postinstall

# 1.2.5

* Add more logging

# 1.2.4

* SSM Agent already installed on Ubuntu 22.04

# 1.2.3

* Add some logging

# 1.2.2

* Fix issue with pip3 symlink

# 1.2.1

* Remove 'set +u' from preinstall script
* Remove duplicate postinstall script

# 1.2.0

* Adding common packer templates
* Removing unused or migrated files

# 1.1.0

* Common Makefile commands

# 1.0.0

* Initial development
* PLF excel support
