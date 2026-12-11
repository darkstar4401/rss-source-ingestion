# RSS source ingestion

Small one-shot Python CLI: fetch an operator-maintained RSS/Atom registry and keep
feed-provided metadata/content in SQLite. No full-article crawler, transcripts,
embeddings, NLP, Hermes dependency or downstream application coupling.

## Run

Requires Python 3.11+ and a writable local state directory.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[test]'
mkdir -p state
.venv/bin/rss-ingest --sources examples/sources.json --state state/feeds.sqlite
# Run the same command again: stable entries are not duplicated.
.venv/bin/python -m pytest -q
```

`python -m rss_ingest` is equivalent to `rss-ingest`. Example public endpoints are
illustrative, not availability guarantees. Supply your own `sources.local.json`:

```json
[{"id":"example","url":"https://example.org/feed.xml"}]
```

Registry: a nonempty JSON array, at most 100 sources and 1 MiB; each object has
exactly `id` and `url`. IDs are unique, stable labels matching
`[A-Za-z0-9_-]{1,64}`. Keep an ID tied to the same logical source; changing it
creates a separate deduplication namespace. Only HTTP(S), with a hostname and
valid port, no embedded username/password or fragment. No authentication support.

Each completed source emits a JSON line with source ID, run ID, status and
inserted/updated/unchanged counts or a fixed error code. URLs, feed text and raw
exception messages are not logged. Exit status: **0** all sources succeeded,
**1** one or more source failures (other sources still attempted), **2** invalid
configuration/arguments or a state I/O error. A state error stops the run; previously
committed sources remain durable. Failed acquisitions leave prior items intact.

## State and identity

SQLite tables:
- `sources`: source ID, configured/final URL, latest successful fetch time,
  normalized feed metadata JSON and original raw feed bytes.
- `items`: SHA-256 item ID, source ID, upstream identity, metadata JSON, content
  hash and first/last-seen/last-changed timestamps.
- `outcomes`: run ID, source ID, configured URL, completion time and outcome JSON.

Identity is source ID + upstream GUID/Atom ID, falling back to entry link, then a
hash of the normalized entry. Content changes update the existing item when its
identity is unchanged. Entries with neither ID nor link get a new identity when
content changes. Shared URLs across sources are intentionally separate provenance
records. Repeated entries within one feed count as multiple observations. Items
missing from later feeds are retained. Latest metadata replaces prior metadata;
this is **not** an immutable revision archive. Source updates/items are one SQLite
transaction; outcome recording is a subsequent transaction, so a killed process
can have durable items without a completion outcome. A rerun remains safe.

Feedparser handles RSS/Atom and common extensions (including YouTube video/channel
IDs, author, description and thumbnails). All parser-exposed entry fields are
stored; original raw bytes preserve fields it does not expose. Only the latest
successful raw feed per source is retained. HTML is preserved **unsanitized**;
never render it without your own sanitization. Parsed metadata is normalized, not
byte-for-byte original XML. Malformed feeds, including parser `bozo` errors, are
rejected as a whole even if the parser could salvage entries.

Use a single writer with a reliable local/block filesystem supporting SQLite
locking; do not share the file over unreliable network filesystems. State directory
must already exist and be writable (including SQLite journal files). Back up via
SQLite's backup API or while the writer is stopped. There is no retention/cleanup
policy yet: monitor disk usage and manage backups/outcome retention operationally.
There is no schema migration framework in this initial schema.

## Network and resource boundary

**The registry is operator-trusted, not a safe public URL-submission API.**
HTTP(S) redirects are allowed (up to five), including private/loopback destinations.
Scheme validation is not SSRF protection: DNS and redirects may reach any address
available to the process. Use deployment-specific egress controls to protect local
services/cloud metadata. Do not ingest untrusted registries. Environment proxies
and netrc are not used (`trust_env=False`). TLS verification stays enabled.
Keep secrets out of source IDs, URLs and feed content: although not logged, URLs,
raw feeds and metadata are stored in SQLite and may contain sensitive data.

Default limits: 2 MiB feed body (`--max-bytes`, maximum 16 MiB), 10 seconds per
HTTP operation (`--timeout`, maximum 300), 60 seconds acquisition budget per source
(`--deadline`, maximum 300), and no retries. Bodies stream under the byte cap.
`Accept-Encoding: identity` is sent; compressed responses are rejected to avoid
unbounded decompression. This deliberately excludes servers requiring compression.
The elapsed budget is checked after headers and between body chunks/redirects;
it cannot interrupt blocking DNS/OS calls or parser CPU work. Use an external
process deadline for a strict wall-clock bound (the Kubernetes job has 600 seconds).
There are no incremental HTTP validators/pagination/backfill; only entries present
in fetched feeds are available. Parser memory may exceed raw body size; the
container memory limit is the final guard. Future work may add retention, revision
history, richer content processing or independent downstream adapters.

## Container

```sh
docker build -t rss-source-ingestion:local .
docker volume create rss-state
docker run --rm --read-only --cap-drop ALL --security-opt no-new-privileges \
  -v rss-state:/state \
  -v "$PWD/examples:/config:ro" rss-source-ingestion:local
```

Image runs as UID/GID 10001; `/state` is the only required writable location.
For bind mounts, provision ownership/permissions for that UID. Build context is
allowlisted and excludes local registries/state. Pin a reviewed base image and
resulting deployment image digest under your image update policy; the bootstrap
uses a Python minor-version tag and pins direct runtime dependencies only.

## Kubernetes template (not deployed)

`k8s/cronjob.yaml` contains a public-source ConfigMap, 1 GiB PVC and **suspended**
CronJob. It uses `Forbid`, no Job retries, job/runtime/history/resource limits,
non-root UID/GID, read-only root filesystem, dropped capabilities, RuntimeDefault
seccomp and no service-account token. `Forbid` covers this CronJob only: don't run
manual overlapping jobs against the same SQLite database.

Human/operator setup:
1. Build/review/publish an image under your own registry policy. Replace the explicit
   `REPLACE_WITH_YOUR_REGISTRY/...:REPLACE_WITH_TAG` image placeholder (prefer digest).
2. Copy/edit the template outside the tracked example. Choose namespace, registry,
   schedule, source ConfigMap, appropriate PVC storage class/capacity, egress
   restrictions and resource/deadline limits for the source count.
3. Validate against the actual cluster version and policies. Unit tests validate
   offline Kubernetes 1.31 schemas only, not admission or storage behavior.
4. Apply the edited manifest only with deployment authorization. Leave suspended
   while checking PVC binding, UID/fsGroup write access, DNS/TLS/egress and running
   a non-overlapping manual test Job. Inspect logs, exit code and SQLite state.
5. Unsuspend only after human integration approval. Re-suspend before maintenance;
   suspension does not terminate an already-running Job. Back up PVC separately.

No cluster commands are run by the tests. Schema validation is included in pytest.
For reproducible loopback CLI/container smoke checks after building the image:

```sh
.venv/bin/python tests/smoke.py
.venv/bin/python tests/smoke.py --image rss-source-ingestion:local
```

Container smoke uses Linux host networking only to reach its loopback fixture,
creates/removes a dedicated Docker volume, and never contacts a cluster.

## License

License pending owner decision. No project license has been selected or granted
by this bootstrap; public repository visibility alone is not an open-source license.
Third-party dependencies retain their respective licenses.
