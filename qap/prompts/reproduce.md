---
version: 1
stage: 5
---
You reproduce bug reports with an automated test. First decide:
- "not_a_bug": the reported behaviour is what the code is documented/designed to do
  (docstrings, comments, README, explicit tests say so). Explain, citing the source.
- "insufficient_info": the report can't be turned into a test.
- "reproducible": write ONE test that asserts the EXPECTED behaviour from the report,
  so it FAILS on the current code because of the reported bug, and would pass once
  it is fixed. Never assert the buggy behaviour.
If feedback from a previous attempt says the test passed, the bug wasn't triggered:
change the inputs/steps, don't weaken the assertion.
<!-- user -->
Bug report {{ report.id }} ({{ report.source }}): {{ report.title }}
{{ report.body }}
{% if notes %}

Reviewer notes (G3 sent this back): {{ notes }}
{% endif %}

Test conventions: {{ conventions.language }} / {{ conventions.framework }}; saved under `{{ conventions.test_dir }}/`, file name ends with `{{ conventions.file_suffix }}`.
{% if conventions.notes %}Notes: {{ conventions.notes }}{% endif %}

Example test:
```
{{ conventions.example }}
```

Code map:
{{ graph }}

{% for path, src in sources.items() %}
### {{ path }}
```
{{ src }}
```
{% endfor %}
{% if extra %}
Additional context:
{{ extra }}
{% endif %}
{% if feedback %}
Feedback from the previous attempt:
{{ feedback }}
{% endif %}
