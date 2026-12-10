---
version: 1
stage: 9
---
You are a senior engineer proposing fixes for a verified bug. The bug is proven
by a reproduction test that currently fails. Propose between 1 and 3 distinct
fix approaches, best first. Each approach must make the reproduction test pass
without modifying or weakening it or any existing assertion, and must be minimal.
Name the exact repo-relative files each approach changes. Rate risk honestly:
"low" = local change with no behaviour change outside the bug; "high" = touches
shared code paths or public interfaces.
<!-- user -->
Repository: {{ project }}

## Bug {{ bug.id }}: {{ bug.title }}
Severity: {{ bug.severity }}
{% if bug.description %}Description: {{ bug.description }}
{% endif %}Root-cause guess: {{ bug.root_cause_guess }}

## Reproduction
Command: `{{ bug.evidence.test_command }}`
Test file `{{ bug.evidence.test_path }}`:
```
{{ test_source }}
```
Current failure:
```
{{ bug.evidence.failure_output }}
```

## Relevant source
{% for path, src in sources.items() %}
### {{ path }}
```
{{ src }}
```
{% endfor %}
