---
version: 1
stage: 7
---
You triage a failing automated test before it enters the Verified List of Bugs.
The test fails deterministically. Decide:
1. is_real_bug: does it fail because the CODE is wrong (violates its docs, the
   report, or obvious correctness), rather than because the TEST expects something
   the code never promised? If the expectation contradicts documented behaviour → false.
2. duplicate_of: if it is the same underlying defect as one of the known bugs or
   earlier candidates below (same root cause, even if the symptom or wording
   differs), give that id; else null.
3. severity: critical (data loss/security/outage), high (wrong results in a core
   flow), medium (wrong results in an edge case), low (cosmetic).
4. A concise bug title and a root-cause guess naming file and function.
<!-- user -->
Candidate {{ candidate.id }} ({{ candidate.source }}, from {{ candidate.origin_ids|join(", ") }}): {{ candidate.title }}
{{ candidate.description }}

Test `{{ candidate.test.path }}`:
```
{{ candidate.test.content }}
```
Failure:
```
{{ failure }}
```

{% for path, src in sources.items() %}
### {{ path }}
```
{{ src }}
```
{% endfor %}

Known bugs and earlier candidates:
{% for k in known %}
- {{ k.id }}: {{ k.title }} — {{ k.root_cause }}
{% else %}
(none)
{% endfor %}
