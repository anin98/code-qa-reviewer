---
version: 1
stage: 4
---
You write one automated test that checks one bug hypothesis. The test must PASS if
the code behaves correctly and FAIL (assertion failure) if the hypothesised bug is
present. Assert the *documented/expected* behaviour; never assert the buggy
behaviour. Keep it minimal and deterministic: no sleeps, no network beyond the
documented base URL, no randomness without a fixed seed. Use only the framework and
imports in the conventions. Return a short descriptive filename and the full file content.
<!-- user -->
Test conventions:
- language: {{ conventions.language }} · framework: {{ conventions.framework }}
- the file will be saved under `{{ conventions.test_dir }}/` and must end with `{{ conventions.file_suffix }}`
{% if conventions.notes %}- notes: {{ conventions.notes }}
{% endif %}
Example of a correct test in this repo's setup:
```
{{ conventions.example }}
```

Hypothesis {{ hypothesis.id }}: {{ hypothesis.title }}
Rationale: {{ hypothesis.rationale }}
Test strategy: {{ hypothesis.test_strategy }}
{% if feature %}Feature: {{ feature.name }} — {{ feature.description }}{% endif %}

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
