<p align="center">
  <img src="https://capsule-render.vercel.app/api?type=waving&color=0:0D1117,50:1F6FEB,100:58A6FF&height=110&section=header" alt="" width="100%">
</p>

<h1 align="center">Machine Monitoring (IoT)</h1>

<p align="center"><b>End-to-end IoT · ESP32 · MQTT · FastAPI · TimescaleDB</b></p>

<p align="center">
  <a href="https://github.com/Kauan-V-Marques/monitoramento-iot/actions/workflows/ci.yml"><img src="https://github.com/Kauan-V-Marques/monitoramento-iot/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <img src="https://img.shields.io/badge/ESP32-C%2B%2B-E7352C?logo=espressif&logoColor=white" alt="ESP32">
  <img src="https://img.shields.io/badge/MQTT-Mosquitto-660066?logo=eclipsemosquitto&logoColor=white" alt="MQTT">
  <img src="https://img.shields.io/badge/Python-FastAPI-009688?logo=fastapi&logoColor=white" alt="Python">
  <img src="https://img.shields.io/badge/TimescaleDB-PostgreSQL-FDB515?logo=timescale&logoColor=black" alt="TimescaleDB">
</p>

<p align="center">
  <a href="#architecture">Architecture</a> ·
  <a href="#firmware-esp32-c">Firmware</a> ·
  <a href="#platform-python">Platform</a> ·
  <a href="#time-series-analytics">Analytics</a> ·
  <a href="#rest-api">API</a> ·
  <a href="#getting-started">Getting started</a> ·
  <a href="#tests-and-ci">Tests</a>
</p>

---

An **end-to-end IoT system** to monitor industrial machines, from the sensor to the dashboard:

1. An **ESP32** reads temperature, vibration, current and rotation speed.
2. It publishes the readings over **MQTT**.
3. A **Python** platform stores everything in a time-series database (**TimescaleDB**).
4. The platform detects problems with hysteresis-based alerts and statistical anomaly detection.
5. A **web dashboard updates live** over WebSocket.
6. Time-series analytics on top: **downsampling with continuous aggregates**, compression and
   retention, operational **KPIs** (utilization, energy, MTTR), CSV export and Prometheus metrics.

![Live dashboard with overheating and vibration alerts](docs/painel.png)

> In the screenshot, `fresa-02` is overheating and `prensa-03` has a worn bearing, and both alerts
> opened on their own. `esteira-05` had vibration peaks that opened and then closed alerts.
> All data comes from the built-in simulator.

## Architecture

```mermaid
flowchart LR
    subgraph Machines
      E1[ESP32<br/>NTC · MPU-6050 · ACS712]
      E2[Simulator<br/>N machines]
    end
    E1 -- "fabrica/+/telemetria (JSON)" --> B((Mosquitto))
    E2 -- MQTT --> B
    B -- subscribe --> I[Ingestor<br/>validate · store · alerts]
    I --> DB[(TimescaleDB<br/>hypertable)]
    DB -- "continuous aggregate" --> AG[(leituras_1min)]
    I -- WebSocket --> P[Web dashboard]
    P -- REST --> A[FastAPI] --> DB
    A --> AG
    A -- "fabrica/+/comando" --> B
    PR[Prometheus] -- "/metrics" --> A
```

| MQTT topic | Direction | Payload |
|---|---|---|
| `fabrica/<machine>/telemetria` | ESP32 → broker | `{"maquina":"torno-01","temperatura_c":54.26,"vibracao_rms_g":0.312,"corrente_a":6.8,"rpm":1450}` (optional `ts`; without it the arrival time is used, and a `ts` without offset is read as UTC) |
| `fabrica/<machine>/status` | ESP32 → broker | `online` / `offline`. `offline` is the *last will*: the broker publishes it by itself if the ESP32 drops |
| `fabrica/<machine>/comando` | platform → ESP32 | `{"intervalo_ms": 2000}`: changes the sampling interval remotely |

Machine ids follow `^[a-z0-9][a-z0-9-]{1,39}$`; messages with an invalid id, an unknown status or a
payload that fails validation are counted as rejected and never reach the database.

## Firmware (ESP32, C++)

| Sensor | Quantity | How it is computed |
|---|---|---|
| NTC 10k thermistor | Temperature | Voltage divider on the ADC and the Beta-parameter equation |
| MPU-6050 (I2C) | Vibration | 200 samples of the acceleration magnitude at ~1 kHz, RMS with gravity removed |
| ACS712-20A | Current | Hall-effect sensor, minus the 2.5 V offset |
| Inductive sensor | Rotation | Pulses counted in an interrupt |

The conversions are pure functions ([`Sensores.h`](firmware/lib/Sensores/src/Sensores.h)) unit-tested on
the PC with Unity: known thermistor values, disconnected sensor, RMS, current and JSON building.
Wi-Fi and MQTT reconnect automatically.

## Platform (Python)

- **Async ingestion** with `aiomqtt`
  - validates every message with Pydantic and checks that the topic matches the machine in the JSON
  - registers new machines automatically
  - reconnects to the broker with exponential backoff
  - an error while handling one message (e.g. database down) is logged and counted, and never stops
    the ingestion loop
- **TimescaleDB**: the readings table becomes a *hypertable* partitioned by time. History is
  aggregated with `date_bin`, which also works on plain PostgreSQL
- **Alerts with hysteresis**: open after 3 consecutive readings above the threshold and close after 3
  below it, so the alarm does not flicker. Open alerts survive restarts, and a partial unique index
  guarantees a single open alert per machine and type. Temperature and vibration always have a
  limit; an optional **current limit** per machine catches overloads and jams
- **Statistical anomaly detection**: rolling z-score per variable with SQL window functions, which
  flags readings that are unusual *for that machine* even below the fixed alarm limit
- **Downsampling, compression and retention** (details below) and **operational KPIs**
- **Observability**: Prometheus `/metrics` with message outcomes, readings per machine, alert
  transitions, processing latency histogram, open alerts, connected dashboards and database status
- **REST API** (FastAPI, interactive docs at `/docs`) and a **live dashboard** (WebSocket + Chart.js)
  that highlights machines in alert and reconnects automatically
- **Simulator** with deterministic failure profiles (normal, overheating, worn bearing,
  intermittent peaks) to try everything without hardware

## Time-series analytics

### Downsampling: one aggregate, two engines

`leituras_1min` keeps one row per machine and minute with **sums and counts** (not averages), so any
coarser bucket is re-aggregated exactly with `sum(soma) / sum(n)` instead of the classic
"average of averages" mistake:

| Engine | What `leituras_1min` is |
|---|---|
| TimescaleDB | A **continuous aggregate** refreshed every minute by a background policy, with real-time aggregation on (`materialized_only = false`) so the current minute is always included |
| Plain PostgreSQL | A regular view with the same columns (`date_bin`), so the API and its SQL do not change |

`GET /api/maquinas/{id}/agregado?intervalo=1h&inicio=...&fim=...` returns average, minimum and
maximum per bucket (`1m`, `5m`, `15m`, `1h`, `6h`, `1d`) for windows of up to 90 days, plus the share
of readings where the machine was running.

### Compression and retention

On TimescaleDB raw chunks older than 7 days are **compressed** (segmented by machine). A background
job applies **retention** every hour (`RETENCAO_DIAS`, default 30, `0` disables it): on TimescaleDB it
drops whole chunks with `drop_chunks` (instant, no table bloat) while the minute aggregate keeps the
long-term history; on plain PostgreSQL it falls back to `DELETE`. Closed alerts older than the
retention window are removed too; open alerts never are.

### Operational KPIs

`GET /api/maquinas/{id}/indicadores?horas=24`:

| KPI | Definition |
|---|---|
| `cobertura_dados_pct` | Minutes with at least one reading ÷ minutes in the window (is the sensor reporting?) |
| `utilizacao_pct` | Minutes where most readings had `rpm > 0` ÷ minutes with data |
| `temperatura_c` / `vibracao_rms_g` | Mean, **p95** (`percentile_cont`) and maximum over the raw readings |
| `corrente_a.ampere_hora` | Integral of the per-minute average current |
| `energia_kwh_estimada` | √3 · `TENSAO_V` · `FATOR_POTENCIA` · A·h / 1000 (three-phase active power) |
| `alertas.mttr_min` | Mean time to recover: average duration of the closed alerts |
| `alertas.tempo_em_alerta_min` | Alert time overlapping the window (open alerts count until now) |

### Anomaly detection

`GET /api/maquinas/{id}/anomalias?minutos=60&janela=30&z=3` compares every reading with the mean and
standard deviation of the **previous** `janela` readings of the same machine (window functions,
`ROWS BETWEEN n PRECEDING AND 1 PRECEDING`, so a spike cannot hide inside its own baseline) and
returns the ones whose |z| exceeds the threshold, for temperature, vibration and current.

### Export

`GET /api/maquinas/{id}/leituras.csv?inicio=...&fim=...` streams raw readings straight from
PostgreSQL with `COPY ... TO STDOUT`: nothing is buffered in Python, so a month of data costs the same
memory as a minute. Ready for pandas, Excel or a data lake landing zone.

## REST API

Interactive documentation (OpenAPI/Swagger) is generated by FastAPI at
[`http://localhost:8000/docs`](http://localhost:8000/docs).

| Method | Route | Description |
|---|---|---|
| GET | `/api/saude` | Health: database status, storage engine and ingestion counters (503 when the database is down) |
| GET | `/api/resumo` | Fleet overview: machines online/silent, open alerts, readings per minute |
| GET | `/api/maquinas` | Every machine with its latest reading and open alert count |
| GET | `/api/maquinas/{id}/historico?minutos=30&pontos=60` | Recent history for the live chart (average temperature/current/rpm, max vibration per bucket) |
| GET | `/api/maquinas/{id}/agregado?intervalo=15m&inicio=&fim=` | Downsampled series from the 1-minute aggregate (up to 90 days) |
| GET | `/api/maquinas/{id}/indicadores?horas=24` | Operational KPIs (coverage, utilization, p95, energy, MTTR) |
| GET | `/api/maquinas/{id}/anomalias?minutos=60&janela=30&z=3` | Rolling z-score outliers |
| GET | `/api/maquinas/{id}/leituras.csv?inicio=&fim=` | Raw readings as streamed CSV (up to 31 days) |
| PUT | `/api/maquinas/{id}/limites` | Per-machine alert thresholds (temperature, vibration, optional current) |
| POST | `/api/maquinas/{id}/comando` | Publish a command to the device (202; 503 if the broker is down) |
| GET | `/api/alertas?abertos=true&maquina=torno-01&limite=50` | Alerts, most recent first |
| WS | `/ws` | Live stream of `leitura`, `alerta` and `status` events |
| GET | `/metrics` | Prometheus metrics |
| GET | `/` | Web dashboard |

```bash
curl localhost:8000/api/saude
# {"status":"ok","banco":"ok","mensagens_recebidas":200,"mensagens_rejeitadas":0,
#  "mensagens_com_erro":0,"paineis_conectados":1,"armazenamento":"timescaledb","versao":"1.2.0"}

# limite_corrente_a is optional: omit it to keep the current value, null disables the current alarm
curl -X PUT localhost:8000/api/maquinas/torno-01/limites \
  -H 'Content-Type: application/json' \
  -d '{"limite_temperatura_c": 70, "limite_vibracao_g": 0.6, "limite_corrente_a": 15}'

curl "localhost:8000/api/maquinas/torno-01/agregado?intervalo=1h"
curl "localhost:8000/api/maquinas/torno-01/indicadores?horas=8"
curl -OJ "localhost:8000/api/maquinas/torno-01/leituras.csv"

curl -X POST localhost:8000/api/maquinas/torno-01/comando \
  -H 'Content-Type: application/json' -d '{"intervalo_ms": 2000}'

curl "localhost:8000/api/alertas?abertos=true"
```

## Getting started

**With Docker** (broker, TimescaleDB, platform and simulator, all with healthchecks):

```bash
docker compose up --build
```

Then open http://localhost:8000. Within a few minutes the simulated machines start raising alerts.

**Platform outside Docker** (with PostgreSQL/TimescaleDB and Mosquitto running locally):

```bash
make install      # .venv + pip install -e "plataforma[dev]"
make run          # python -m plataforma --porta 8000
make simulate     # 5 simulated machines publishing to localhost:1883
```

Run `make` with no arguments to list every target (`lint`, `test`, `test-e2e`, `coverage`, `up`, ...).

**With a real ESP32:**

```bash
cd firmware
cp include/secrets.example.h include/secrets.h   # Wi-Fi credentials and broker IP
pio run -e esp32dev -t upload
pio device monitor
```

Then just remove the `simulador` service from the compose file.

### Configuration

| Variable | Default | Description |
|---|---|---|
| `DATABASE_URL` | `postgresql://iot:iot@localhost:5432/iot` | PostgreSQL/TimescaleDB connection |
| `MQTT_HOST` / `MQTT_PORT` | `localhost` / `1883` | Broker address |
| `MQTT_ATIVO` | `true` | `false` runs the API without the MQTT ingestor (accepts true/false, 1/0, yes/no, on/off) |
| `MQTT_CLIENT_ID` | `plataforma-ingestor` | MQTT client id (must be unique per running instance) |
| `RETENCAO_DIAS` | `30` | Raw data retention in days (`0` disables the retention job) |
| `TENSAO_V` / `FATOR_POTENCIA` | `380` / `0.85` | Line voltage and power factor used to estimate energy |
| `LOG_LEVEL` | `INFO` | Log level |

See [`.env.example`](.env.example).

## Tests and CI

| Part | What is tested |
|---|---|
| Firmware (9 Unity tests) | Thermistor (known value, short and open circuit), vibration RMS, MPU-6050, current, JSON and small buffer |
| Alerts (10) | Isolated reading does not trigger, opens after 3 in a row, hysteresis on closing, exact threshold, faulty sensor, independence between machines, restore after restart, invalid settings |
| Ingestor (18, in-memory fakes) | Topic and id validation, status payloads, ignored topics, alerts pushed to the dashboard, optional current alarm, metrics per outcome, a database error does not stop ingestion |
| Simulator and models (21) | Deterministic readings, unique machine names for any fleet size, CLI validation, each failure profile raises the expected alert, timestamps and validation rules |
| Configuration (23) and WebSocket hub (4) | Boolean env parsing, environment overrides, retention/energy settings validation, broadcast and disconnected clients |
| Platform (16, real PostgreSQL) | Auto-registration, invalid messages, alerts opening/closing, per-machine thresholds, history, *last will*, WebSocket, health 503, alert filters, commands, hypertable on TimescaleDB |
| Analytics (16, real PostgreSQL / TimescaleDB) | Exact re-aggregation of minute buckets, window validation, KPIs (coverage, utilization, p95, energy, MTTR), anomaly detection below the alarm limit, fleet summary, streamed CSV, retention, retention job resilience, current alarm, Prometheus metrics, continuous aggregate and compression policies on TimescaleDB |
| End to end (2, real Mosquitto) | Simulator → broker → platform → database, and a command delivered from the API to a device |

```bash
make test-unit    # no database or broker needed
make test         # needs PostgreSQL on TEST_DATABASE_URL
make test-e2e     # also uses a Mosquitto on localhost (MQTT_TEST_HOST)
```

GitHub Actions runs the firmware tests and **builds it for the ESP32**, lints the platform with ruff,
runs the platform tests on **Python 3.11, 3.12 and 3.13** against **real TimescaleDB and Mosquitto**
(failing under 85% coverage), and brings the whole Docker Compose stack up until every healthcheck
is green before smoke-testing the API, the analytics endpoints, the CSV export and `/metrics` with the
simulator feeding real data.

## Project structure

```text
monitoramento-iot/
├── firmware/                 # ESP32 (PlatformIO, Arduino framework)
│   ├── src/main.cpp          # Wi-Fi, MQTT, sampling loop, remote commands
│   ├── lib/Sensores/         # pure sensor conversion functions
│   └── test/                 # Unity tests run on the PC
├── plataforma/               # Python platform (FastAPI)
│   ├── plataforma/
│   │   ├── app.py            # REST API, WebSocket, dashboard, retention job
│   │   ├── agregacao.py      # 1-minute aggregate (continuous aggregate or view), compression
│   │   ├── ingestao.py       # MQTT ingestion
│   │   ├── alertas.py        # hysteresis alert evaluator
│   │   ├── banco.py          # async psycopg repository (analytics SQL, COPY export, retention)
│   │   ├── metricas.py       # Prometheus metrics
│   │   ├── banco.sql         # idempotent schema + hypertable
│   │   ├── config.py         # environment settings
│   │   ├── modelos.py        # Pydantic message models
│   │   ├── simulador.py      # simulated machines
│   │   ├── tempo_real.py     # WebSocket hub
│   │   └── painel/           # dashboard (HTML, CSS, JS)
│   ├── tests/
│   └── Dockerfile
├── infra/mosquitto.conf      # development broker (no auth)
├── docker-compose.yml
└── Makefile
```

---

<details>
<summary>Português</summary>

### Monitoramento de Máquinas (IoT de ponta a ponta)

Firmware para ESP32 (C++/PlatformIO) lê temperatura (termistor NTC, equação Beta), vibração
(MPU-6050, RMS sem a gravidade), corrente (ACS712) e rotação, e publica JSON via **MQTT** com status
online/offline por *last will* e comandos remotos. Uma plataforma em **Python/FastAPI** recebe as
mensagens de forma assíncrona (aiomqtt + validação com Pydantic), grava numa *hypertable* do
**TimescaleDB**, abre alertas com histerese e transmite tudo para um **painel ao vivo por WebSocket**
(Chart.js). Inclui simulador de máquinas com defeitos, Docker Compose (Mosquitto, TimescaleDB,
plataforma e simulador) com healthchecks e CI que testa o firmware, compila para ESP32 e roda testes
de ponta a ponta contra Mosquitto e TimescaleDB reais.

A camada analítica faz *downsampling* com **continuous aggregate** de 1 minuto (somas e contagens,
para reagregar sem erro de "média das médias"), compressão e retenção de chunks, indicadores
operacionais (cobertura de dados, utilização, p95, energia estimada, MTTR), detecção de anomalias
por z-score móvel com funções de janela, exportação CSV em streaming via `COPY` e métricas
Prometheus em `/metrics`.

</details>

---

<p align="center">
  Made by <a href="https://github.com/Kauan-V-Marques"><b>Kauan Victor Marques</b></a> ·
  <a href="https://kauan-v-marques.github.io/curriculo/">Résumé</a> ·
  <a href="https://github.com/Kauan-V-Marques?tab=repositories">More projects</a>
</p>

<p align="center">
  <img src="https://capsule-render.vercel.app/api?type=waving&color=0:0D1117,50:1F6FEB,100:58A6FF&height=80&section=footer" alt="" width="100%">
</p>
