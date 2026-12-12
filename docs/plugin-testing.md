# Testing plugin releases

This is the shared maintainer acceptance procedure for catalogue submissions.
Contributors can run the same checks before requesting a review. It separates
catalogue validation, the published package, plugin behavior, and live operation:
passing one does not prove the others.

The repository remains metadata-only: keep wheels, plugin source checkouts,
virtual environments, logs and test data outside this checkout. The files under
[`acceptance/`](../acceptance/) are test adapters, not plugin runtime code.
Nothing here changes publishing policy, registers a producer for automatic
publishing, approves a release, or replaces a maintainer review.

## What we expect from a submission

Check the [Plugin Catalogue Policy](https://docs.openhop.dev/projects/openhop-repeater/plugin-catalogue-policy/)
before testing a new listing or update. Passing traffic tests does not make a
mesh bot eligible. If the plugin can transmit, include the results of the
[mesh transmission checks](#mesh-transmissions) below.

Follow [Adding a third-party app](third-party-apps.md) for the submission and
[Building plugin wheels](plugin-wheel-development.md) for the host contract.
Provide the exact source revision, versioned public wheel URL, downloaded-byte
SHA-256, supported Repeater/Python versions, and the commands and results below.
Label synthetic fixtures, actual package installation, and production/RF evidence
separately. Do not include credentials, real configuration, identities, packet
payloads, or private host details in public test evidence.

### 1. Catalogue metadata

Run from the catalogue checkout:

```sh
uv run --no-project --isolated --with pytest --with jsonschema \
  --with packaging python -m pytest -q -rs
uv run --no-project --isolated --with jsonschema --with packaging \
  python scripts/validate_catalogue.py
```

Preserve unrelated entries and top-level fields. Check the actual integration
with current `main`, not just the producer's old base. An ordinary third-party
submission follows the human-reviewed path; it does not need registration in
`approved-apps.json`. A fork run awaiting authorization is not a failed test, and
a green reconciliation workflow does not prove its separately issued policy
check passed.

### 2. Published artifact and host installation

Review the artifact before executing it. A venv prevents dependency collisions;
it is **not a security sandbox**. Use a disposable unprivileged environment for
untrusted code. Do not mount production config, radio devices, credential stores,
or a real Repeater data directory into it.

- Download the versioned public release asset without a GitHub token, hash those
  exact bytes, and compare the catalogue value. Do not substitute a local build
  or a moving `latest` URL.
- Inspect ZIP paths, duplicate names, symlinks, decompressed sizes, distribution
  metadata, console scripts and manifest discovery paths. Require complete wheel
  `RECORD` coverage and matching hashes/sizes in both directions.
- Compare packaged Python/resources/defaults/license files with the submitted
  source revision. A source-suite pass is not evidence about different wheel
  bytes. For a corrective release, check the preceding public asset remains
  unchanged; publish a new version rather than replacing an existing asset.
- Use the actual Repeater manifest loader and installer, first at the declared
  minimum host and then at the current target revision. In scratch storage,
  install disabled, confirm defaults/resources/entrypoint, change a synthetic
  setting, reinstall, and check that settings and enabled state are preserved.
  Do not start a radio or production daemon for this installation check.

The [wheel-development guide](plugin-wheel-development.md) describes discovery
and loader validation. Record the exact host source SHA and actual Python minor
version used. Keep parser-only checks, real installer checks and process startup
as distinct evidence levels.

### 3. Installed-wheel tests

Install noneditably in a fresh venv on the minimum supported Python and the
normal deployment/CI Python. Unset inherited `PYTHONPATH`; check that the module
comes from that venv and agrees with the distribution version. Run from outside
the producer checkout so it cannot shadow the installation.

For the producer's own suite, use the exact submitted tests and necessary build
helpers as scaffolding. Populate runtime defaults, UI and manifests from the
verified wheel, not from the source checkout. Run counted tests with skip reasons
and retain their JUnit output. Collection/setup errors and skipped cases are not
acceptance passes. Do not add repeated interpreter runs into a larger fictional
unique-test count.

### 4. Behavior-specific checks

Choose checks that match what the plugin actually does; this is not a demand
that every plugin implement an exporter or a companion lifecycle.

| Boundary | Acceptance examples |
| --- | --- |
| Install/update | Correct manifest and entrypoint; preserved config; compatible minimum/current hosts |
| Credentials/network | Required auth; no credentials forwarded to an unintended redirect target; redacted displays; no undeclared destinations |
| Persistence | Successful save/reopen; failed writes do not authorize progress; bounded pending state; concurrent saves cannot overtake newer values |
| Export/backfill | Actual host response shapes; pagination and tied timestamps; transient errors; retries; no silent gap after restart |
| Resource limits | Concurrent admission remains bounded; queue loss is visible; every retry/scheduler fast path waits when work is ineligible |
| Shutdown/recovery | Blocked HTTP and spool writes; ownership races; bounded exit; late completion; separate-process replay/re-fetch |
| Manual/dry-run modes | Truthful exit status; bounded failures; isolation from a running service; no destructive dry run |
| UI/companion features | Packaged assets; reconnect/auth lifecycle; removal/revocation/off controls, where applicable |

Use real temporary files, real domain objects and loopback transports where
practical. Mock only an explicit fault or unavailable boundary. A loopback fake
is not a real InfluxDB/Repeater deployment, and a file/directory fsync injection
is not a physical power-cut test. Declare documented, bounded loss policies and
host-owned limitations rather than silently asserting stronger guarantees.

Use desired-behavior assertions. When reporting a regression, run the same
behavioral check on the exact previous release/base to distinguish an introduced
failure from inherited behavior or an adapter that needs updating. Release
worker gates and join processes/threads in `finally`, even when a test's setup
assertion fails. Avoid asserting an incidental exact partial-queue count when
safer admission can correctly block earlier.

#### Mesh transmissions

If the plugin never transmits on the mesh, say so and skip this section.
Otherwise, test each send path, including optional features and bridges, with
a simulated radio or companion in the isolated environment. Record each packet
handed off for transmission and compare the counts with the
[declared limits](https://docs.openhop.dev/projects/openhop-repeater/plugin-catalogue-policy/#before-you-submit).

| Test | Expected result |
| --- | --- |
| Start with fresh settings, then trigger a permitted send. | Unsolicited announcements are off by default. The outgoing packet uses the selected destination and scope. |
| Trigger simultaneous sends across users or channels and sustain the load for a full rate-limit window. | Packet counts stay within both per-action and plugin-wide limits, including multipart sends and retries. |
| Replay a duplicate event. For bridges, feed the output back into the input. | No duplicate broadcast or forwarding loop. |
| Interrupt delivery, then test reconnect and restart with queued work. | Retries back off, the queue stays bounded and stale work is discarded without a burst on recovery. |
| Disable transmission with a send queued, then release the queue and trigger another send. | After disable completes, neither the queued send nor the new one reaches the radio. |

Report the configured limits, time window, observed counts and what you simulated.
These are plugin acceptance checks, not tests run by catalogue CI.

## Runnable InfluxDB Exporter acceptance profile

[`acceptance/influxdb/`](../acceptance/influxdb/) publishes the regression checks
used for the InfluxDB Exporter review, cleaned of reviewer-specific paths and
configuration. This is an **app-specific adapter**, not a generic compatibility
API or catalogue approval certificate. Its starting reference is exporter
**0.2.6**. Future internal-interface changes may require adapting the fixtures;
triage such failures before calling them plugin defects, without weakening the
behavioral assertions merely to get a green run.

The profile runs on a disposable POSIX/Linux environment with Python 3.10 or
later, the noneditable wheel, and pytest. It needs no InfluxDB installation, live
Repeater, API credentials, radio, root privileges or producer source checkout.
The stream section additionally reads an explicitly supplied immutable Repeater
source checkout/export. It extracts the host's actual SQLite retrieval method
for a temporary SQLite fixture; it does not start the host.

| Section | Coverage |
| --- | --- |
| `writer` | Failed spool/checkpoint recovery; held and backlog retry waiting; shutdown ownership; overflow; dry-run preservation; fsync ordering/failure; cancelled imports |
| `lifecycle` | Hung spool takeover and late results; concurrent state saves; unreadable-file recovery; healthy replay slices |
| `runtime` | Redirect matrix for REST/SSE/WebSocket/collector; config redaction; process locking; bounded state; CLI startup/backfill/rejection/outage/dry-run boundaries |
| `streams` | Actual SQLite timestamp pagination; transient empty answers; corroboration; resumed imports and concurrent arrivals; bounded manual retries/404 skip; concurrent admission |

HTTP servers bind only to loopback. The runtime backfill cases use a synthetic
importer with the real CLI/writer/HTTP boundaries and shorten the no-progress
window/retry ceiling to keep the tests bounded. Other injected delays are labeled
in the tests. No profile result establishes production load, physical RF,
physical power-loss safety, every dependency version, or literal 60-second CLI
timing. Those require separately recorded acceptance where relevant.

### Reproduce the reviewed release

The following is a **pinned review example**, not a second source of approved
catalogue versions. For another release, replace the version, URL and checksum
with that submission's exact values. Keep all work outside the catalogue tree.
Prerequisites: Git, curl, `sha256sum`, Python and uv.

```sh
# Start in the catalogue checkout containing this guide; run as a shell script.
set -eu
CATALOGUE_DIR="$(pwd)"
REVIEW_DIR="$(mktemp -d)"
mkdir -p "$REVIEW_DIR/tmp"
export TMPDIR="$REVIEW_DIR/tmp"
VERSION="0.2.6"
WHEEL="openhop_influxdb_plugin-${VERSION}-py3-none-any.whl"
URL="https://github.com/rkoberholtz/openhop-influxdb-plugin/releases/download/v${VERSION}/${WHEEL}"
SHA256="ecbdd7179da9356bf9d3ccaf1b1d052990e1af3828dcf834bae0c4ea268f7672"

curl --fail --location --proto '=https' --proto-redir '=https' \
  --max-time 120 --max-filesize 52428800 --output "$REVIEW_DIR/$WHEEL" "$URL"
printf '%s  %s\n' "$SHA256" "$REVIEW_DIR/$WHEEL" | sha256sum --check -

# Declared minimum host used by this example; use a separate pinned checkout
# for an additional current-target run, and record that full SHA too.
git clone --filter=blob:none --no-checkout \
  https://github.com/openhop-dev/openhop_repeater.git "$REVIEW_DIR/repeater"
git -C "$REVIEW_DIR/repeater" checkout --detach \
  13eb8b2ea8b1cdb4a07ed6e282dc99e3aa8a5a8b

for PYTHON in 3.10 3.11; do
  VENV="$REVIEW_DIR/python-$PYTHON"
  uv venv --python "$PYTHON" "$VENV"
  uv pip install --python "$VENV/bin/python" \
    "$REVIEW_DIR/$WHEEL" 'pytest==9.1.1'
  env -u PYTHONPATH "$VENV/bin/python" \
    "$CATALOGUE_DIR/scripts/run_influxdb_acceptance.py" \
    --python "$VENV/bin/python" --expected-version "$VERSION" \
    --repeater-source "$REVIEW_DIR/repeater" \
    --output "$REVIEW_DIR/acceptance-$PYTHON"
done

printf 'Evidence retained in %s\n' "$REVIEW_DIR"
```

Run each command with error checking in automation (`set -e` in a shell script).
Do not continue after a failed checksum, install, or test. The wheel's normal
filename is preserved because pip rejects arbitrary names such as `candidate.whl`.
The runner never downloads or installs anything itself, and refuses an existing
output directory rather than overwriting an earlier receipt. It unsets
`PYTHONPATH`/`PYTHONHOME`, disables unrelated pytest plugin autoloading, verifies
wheel import provenance, uses owned temporary data, and bounds the pytest process
group. Any failed, skipped or uncollected selected check gives a nonzero result.

The output contains `pytest.log`, `pytest.xml`, and `receipt.json`. The receipt
records the imported version, interpreter, module origin, host revision (when
Git metadata is available), sections and actual testcase outcomes. Receipts can
contain local filesystem paths: review/redact them before posting publicly.
Results are not committed to this repository.

To repeat only selected sections, give `--section writer`, `--section lifecycle`,
`--section runtime` or `--section streams`, repeating the option as needed. The
stream section requires `--repeater-source`; this prevents an omitted host input
from quietly turning a full run into a passing partial run. Use a new output
directory for each invocation.

To exercise the minimum supported WebSocket library, use a separate wheel venv
with `websocket-client==1.6.0`, then repeat the runtime section. Do not change a
production installation or silently downgrade the primary test environment.

### Check that a regression test actually detects the bug

A useful historical control is the writer section against the published 0.2.4
wheel: the backlog-retry test is expected to fail, whereas it passes on 0.2.6.
Use a separate noneditable venv and `--expected-version 0.2.4 --section writer`;
retain the failed JUnit/log as a **red control**, not as candidate acceptance.
Not every newer adapter applies unchanged to every older version. Missing
helpers or a changed fixture interface alone do not prove an introduced defect.

## Relationship to catalogue CI and approval

The app-specific modules are named `checks_*.py`, not `test_*.py`, and have no
collection-time `conftest.py`. Normal catalogue pytest therefore remains a cheap
metadata/policy check without importing a submitted plugin or installing its
runtime dependencies. The runner selects profile files explicitly. No privileged
workflow runs a producer wheel, and this change adds no automatic execution or
approval gate.

When reporting a review, identify the tested PR/source/base/wheel, distinguish
submitted-suite results from extra acceptance probes, explain skips and host
limitations, and state a direct verdict. Maintainer approval, required hosted
checks, protected merge, release publication and live deployment remain separate
authorizations and verification steps.
