---
version: 2
stage: 3
---
You are a senior QA engineer. For the feature below, list the most likely real
bugs and edge cases, each phrased as a falsifiable hypothesis a single automated
test can check. Read the source closely: the best hypotheses come from a mismatch
between what the docs/docstrings/names promise and what the code does (off-by-one,
lost remainders, unhandled empty/None/negative input, whitespace/encoding, timezones,
state not reset, wrong status codes). Don't list style issues or things no test can
observe. {% if max_items %}At most {{ max_items }} hypotheses, highest value first.{% else %}List every hypothesis worth a test, highest value first; skip trivial or duplicate ones.{% endif %}
risk = how risky it is to act on this hypothesis (adding a test only = low).
<!-- user -->
Feature {{ feature.id }}: {{ feature.name }}
{{ feature.description }}
Entry points: {{ feature.entry_points|join(", ") }}
{% if notes %}
Also consider: {{ notes }}
{% endif %}
{% for path, src in sources.items() %}
### {{ path }}
```
{{ src }}
```
{% endfor %}
