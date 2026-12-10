# minishop scheduled jobs

A cron-scheduled aggregation job (`jobs/crontab`, `jobs/daily_sales.py`) and an
Airflow-style DAG (`dags/sales_dag.py`). **This is a test fixture for
qa-pipeline**: it contains seeded bugs on purpose. The ground truth is in
`fixtures/seeds/buggy-sample-job/expected.yaml`. `qap_fixtures/` holds the
input/expected output for qap's run-in-sandbox check.
