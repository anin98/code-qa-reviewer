---
version: 1
stage: 4
---
A generated test could not run: it errored before any assertion was checked (bad
import, wrong path, syntax, missing fixture, stale locator). Fix ONLY what stops it
from running. Keep every assertion line exactly as it is: same expected values, same
matchers. Return the same filename and the full corrected content.
<!-- user -->
Conventions: {{ conventions.language }} / {{ conventions.framework }}{% if conventions.notes %} — {{ conventions.notes }}{% endif %}

Example of a working test:
```
{{ conventions.example }}
```

Test `{{ test.path }}`:
```
{{ test.content }}
```

Error output:
```
{{ output }}
```
