# Plugins

Target-specific behaviour lives in plugins; the core pipeline doesn't depend on the target.

## Protocol (`qap/plugins/base.py`)

```python
class TargetPlugin(Protocol):
    name: str
    def detect(self, project) -> bool
    def extract_features(self, ctx) -> list[Feature]              # stage 1
    def generate_tests(self, ctx, hyps) -> list[GeneratedTest]     # stage 4
    def run_tests(self, ctx, tests) -> list[TestResult]            # stage 4
    def reproduce(self, ctx, report) -> Evidence | None            # stage 5
    def default_suite_command(self, project) -> str                # stage 10/11
    def classify_failure(self, exit_code, output) -> "fail"|"pass"|"error"   # validation
```

The last two aren't in spec §6's sketch, but the validation box and stage 11
need them: "the test failed" means something different for each tool. pytest exit 1
is a failure, while exit 2–5 or a collection error is an *error*, which never
counts as evidence.

## Registering

```toml
[project.entry-points."qap.plugins"]
web = "my_package.web:WebPlugin"
```

`qap.yaml` lists the plugins to use (`plugins: [python, web]`). The first one is
primary for suite commands and failure classification.

## Status

| Plugin | Phase | Built |
|---|---|---|
| `python` | 1–2 | `detect`, `default_suite_command`, `classify_failure`. Reproduction/generation arrive in phase 2–3 |
| `web` | 3 | placeholder |
| `api` | 4 | placeholder |
| `job` | 4 | placeholder |

All plugin test execution goes through `ctx.sandbox` (Docker). Web/API plugins
must only target the `base_url` in `qap.yaml`, which should be staging or local.
