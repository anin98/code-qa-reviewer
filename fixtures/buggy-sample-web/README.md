# Tiny Todo (qa-pipeline fixture)

A static web app (plain HTML + JS, no build step) with **seeded UI bugs on purpose**.
Don't fix them here. Ground truth: `fixtures/seeds/buggy-sample-web/expected.yaml`.

Serve: `python3 -m http.server 8000 --bind 127.0.0.1 --directory app`, then open http://127.0.0.1:8000/index.html
