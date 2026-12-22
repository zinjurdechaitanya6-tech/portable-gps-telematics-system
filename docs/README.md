# Project Technical Documentation

This folder contains the complete technical documentation for **Project 2** (Vehicle Telematics Demonstration), maintained continuously as implementation progresses.

## Documentation Index

| File | Purpose |
| :--- | :--- |
| [01_architecture.md](./01_architecture.md) | Overall system architecture, design choices, and component boundaries |
| [02_data_flow.md](./02_data_flow.md) | End-to-end data flow from simulation/ingestion to local display |
| [03_modules.md](./03_modules.md) | Detailed breakdown of each module, its interfaces, and internal logic |
| [04_dataset.md](./04_dataset.md) | Simulated telemetry schema and constraints |
| [05_model_and_learning.md](./05_model_and_learning.md) | Model architecture, training mechanics, hyperparameters, and evaluation (pending ML phase) |
| [06_execution_log.md](./06_execution_log.md) | Chronological log of implemented steps and validation results |
| [07_academic_demonstration_package.md](./07_academic_demonstration_package.md) | Final academic handover package (setup, demo sequence, architecture, results, limitations) |

## Status
- **Current Phase:** Step 10 Complete — Local acceptance test suite (`telematics/acceptance.py`, `--run-acceptance`) generating `data/acceptance_report.md`, and 51 passing unit tests. Hardware deployment, live cloud InfluxDB/Grafana, external notification delivery, and physical relay actuation remain pending/excluded.
