# minishop inventory API

A stdlib-only JSON API (`python app/server.py --port 8080`) with an OpenAPI
document (`openapi.json`). **This is a test fixture for qa-pipeline**: it
contains seeded bugs on purpose. Don't fix them here. The ground truth is in
`fixtures/seeds/buggy-sample-api/expected.yaml`.

Unit tests: `python -m pytest -q`
