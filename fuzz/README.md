# Fuzzing

[Atheris](https://github.com/google/atheris) targets for the code that parses untrusted or
hand-edited text. Each target checks an invariant, not just "does not crash".

| Target | Code under test | Invariant |
|---|---|---|
| `fuzz_sloc.py` | `scripts/compare_os_sloc.count_text_sloc` | SLOC never exceeds the non-blank line count; trailing blank lines never change it |
| `fuzz_trace.py` | `harness/observability.extract_trace_details` | Any JSON document yields a well-formed summary; proxy services are a subset of services |
| `fuzz_network_plan.py` | `harness/config.parse_network_plan` | Only `ValueError` on bad input; an accepted plan keeps every guest inside the subnet and renders exactly the expected dnsmasq lines |
| `fuzz_etcd_probe.py` | `harness/rolling.parse_etcd_probe_output` | Only `ValueError` on bad input; fields are always the right types |
| `fuzz_manifest_lock.py` | `harness/upstream_manifests.loads_manifest_lock` | Only `ValueError` on bad input; an accepted lock only builds `https://github.com/<repo>/releases/download/<tag>/<asset>` URLs, lowercase sha256 pins, destinations under `manifests/`, and Flux artifact mirror targets that stay below the given registry with a well-formed digest |
| `fuzz_airgap_path.py` | `harness/airgap_http_server.resolve_artifact` | A request path only ever resolves to a regular file inside the artifact root (`..`, encodings, symlinks) |

Seed inputs live in `corpus/<target>/`. For `fuzz_sloc.py` and `fuzz_trace.py` the first byte of
an input selects the comment syntax or the distro, and the rest is the file or JSON body.

## Run locally

```bash
python3.12 -m venv .venv-fuzz
.venv-fuzz/bin/pip install --only-binary ':all:' --require-hashes -r fuzz/requirements.txt
mkdir -p /tmp/corpus-sloc && cp fuzz/corpus/sloc/* /tmp/corpus-sloc/
PYTHONPATH=. .venv-fuzz/bin/python fuzz/fuzz_sloc.py /tmp/corpus-sloc -max_total_time=60
```

`fuzz/requirements.txt` is generated with hashes from `fuzz/requirements.in`:

```bash
uv pip compile fuzz/requirements.in --generate-hashes --python-version 3.12 \
  --python-platform x86_64-manylinux_2_28 --only-binary :all: -o fuzz/requirements.txt
```

## CI

`.github/workflows/fuzz.yml` runs every target for 60 s on each pull request and push to `main`,
and for 10 minutes daily. The corpus is cached between runs and crash inputs are uploaded as an
artifact when a target fails.
