# Report how many rows the nightly load wrote

Owner: Data platform team. Workload: Data pipeline. Platform: Python batch jobs.

## Problem

The nightly load prints the window it loads, but nobody can tell from the log whether it actually wrote data.

## What we need

jobs.nightly_load.run must accept the rows to load as a list and return how many rows it loaded.
An empty list must return 0 and still print the window start.

## Constraints

The DAG schedule and task list in dags/warehouse_dag.py must not change.

## Out of scope

Writing to a real warehouse.
