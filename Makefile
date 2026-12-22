.DEFAULT_GOAL := help
PYTHON ?= python3
VENV ?= .venv
BIN := $(abspath $(VENV))/bin
PLATAFORMA := plataforma

export TEST_DATABASE_URL ?= postgresql://iot:iot@localhost:5432/iot

.PHONY: help install lint format test test-unit test-e2e coverage run simulate up down logs \
        firmware-test firmware-build clean

help: ## List the available targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-15s\033[0m %s\n", $$1, $$2}'

install: ## Create .venv and install the platform with dev dependencies
	$(PYTHON) -m venv $(VENV)
	$(BIN)/pip install -e "$(PLATAFORMA)[dev]"

lint: ## Lint and check formatting (same as CI)
	cd $(PLATAFORMA) && $(BIN)/ruff check . && $(BIN)/ruff format --check .

format: ## Auto-fix lint issues and format the code
	cd $(PLATAFORMA) && $(BIN)/ruff check --fix . && $(BIN)/ruff format .

test: ## Platform tests (needs PostgreSQL/TimescaleDB on TEST_DATABASE_URL)
	cd $(PLATAFORMA) && $(BIN)/pytest

test-unit: ## Tests that need neither database nor broker
	cd $(PLATAFORMA) && $(BIN)/pytest tests/test_alertas.py tests/test_config.py tests/test_ingestao.py \
		tests/test_simulador.py tests/test_tempo_real.py

test-e2e: ## Everything, including the end-to-end tests through a local Mosquitto
	cd $(PLATAFORMA) && MQTT_TEST_HOST=localhost $(BIN)/pytest

coverage: ## Platform tests with a coverage report
	cd $(PLATAFORMA) && $(BIN)/pytest --cov --cov-report=term-missing

run: ## Start the platform on :8000 (database and broker on localhost)
	$(BIN)/python -m plataforma --porta 8000

simulate: ## Publish readings from 5 simulated machines to the local broker
	$(BIN)/python -m plataforma.simulador --broker localhost --maquinas 5 --intervalo 1

up: ## Start broker, TimescaleDB, platform and simulator with Docker Compose
	docker compose up --build -d --wait plataforma
	docker compose up -d simulador

down: ## Stop the Docker Compose stack
	docker compose down

logs: ## Follow the platform logs
	docker compose logs -f plataforma

firmware-test: ## Firmware unit tests on the PC (PlatformIO, Unity)
	cd firmware && pio test -e native

firmware-build: ## Build the ESP32 firmware
	cd firmware && pio run -e esp32dev

clean: ## Remove caches and build artifacts
	rm -rf $(PLATAFORMA)/.pytest_cache $(PLATAFORMA)/.ruff_cache $(PLATAFORMA)/.coverage $(PLATAFORMA)/htmlcov
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
