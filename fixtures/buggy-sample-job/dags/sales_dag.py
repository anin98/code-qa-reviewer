"""Airflow-style DAG for the daily sales job (Airflow is not installed in this fixture)."""

from datetime import datetime

from airflow import DAG
from airflow.operators.python import PythonOperator

from jobs.daily_sales import run_for_today

with DAG("daily_sales", schedule="15 2 * * *", start_date=datetime(2026, 1, 1), catchup=False) as dag:
    aggregate = PythonOperator(task_id="aggregate", python_callable=run_for_today)
    notify = PythonOperator(task_id="notify", python_callable=print)
    aggregate >> notify
