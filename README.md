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
  <a href="#rest-api">API</a> ·
  <a href="#getting-started">Getting started</a> ·
  <a href="#tests-and-ci">Tests</a>
</p>

---

An **end-to-end IoT system** to monitor industrial machines, from the sensor to the dashboard:

1. An **ESP32** reads temperature, vibration, current and rotation speed.
2. It publishes the readings over **MQTT**.
3. A **Python** platform stores everything in a time-series database (**TimescaleDB**).
4. The platform detects anomalies with hysteresis-based alerts.
5. A **web dashboard updates live** over WebSocket.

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
    I -- WebSocket --> P[Web dashboard]
    P -- REST --> A[FastAPI] --> DB
    A -- "fabrica/+/comando" --> B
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
  guarantees a single open alert per machine and type
- **REST API** (FastAPI, interactive docs at `/docs`) and a **live dashboard** (WebSocket + Chart.js)
  that highlights machines in alert and reconnects automatically
- **Simulator** with deterministic failure profiles (normal, overheating, worn bearing,
  intermittent peaks) to try everything without hardware

## REST API

Interactive documentation (OpenAPI/Swagger) is generated by FastAPI at
[`http://localhost:8000/docs`](http://localhost:8000/docs).

| Method | Route | Description |
|---|---|---|
| GET | `/api/saude` | Health: database status and ingestion counters (503 when the database is down) |
| GET | `/api/maquinas` | Every machine with its latest reading and open alert count |
| GET | `/api/maquinas/{id}/historico?minutos=30&pontos=60` | Aggregated history (average temperature/current/rpm, max vibration per bucket) |
| PUT | `/api/maquinas/{id}/limites` | Per-machine alert thresholds |
| POST | `/api/maquinas/{id}/comando` | Publish a command to the device (202; 503 if the broker is down) |
| GET | `/api/alertas?abertos=true&maquina=torno-01&limite=50` | Alerts, most recent first |
| WS | `/ws` | Live stream of `leitura`, `alerta` and `status` events |
| GET | `/` | Web dashboard |

```bash
curl localhost:8000/api/saude
# {"status":"ok","banco":"ok","mensagens_recebidas":200,"mensagens_rejeitadas":0,
#  "mensagens_com_erro":0,"paineis_conectados":1}

curl -X PUT localhost:8000/api/maquinas/torno-01/limites \
  -H 'Content-Type: application/json' -d '{"limite_temperatura_c": 70, "limite_vibracao_g": 0.6}'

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
| `LOG_LEVEL` | `INFO` | Log level |

See [`.env.example`](.env.example).

## Tests and CI

| Part | What is tested |
|---|---|
| Firmware (9 Unity tests) | Thermistor (known value, short and open circuit), vibration RMS, MPU-6050, current, JSON and small buffer |
| Alerts (10) | Isolated reading does not trigger, opens after 3 in a row, hysteresis on closing, exact threshold, faulty sensor, independence between machines, restore after restart, invalid settings |
| Ingestor (16, in-memory fakes) | Topic and id validation, status payloads, ignored topics, alerts pushed to the dashboard, a database error does not stop ingestion |
| Simulator and models (21) | Deterministic readings, unique machine names for any fleet size, CLI validation, each failure profile raises the expected alert, timestamps and validation rules |
| Configuration (18) and WebSocket hub (4) | Boolean env parsing, environment overrides, broadcast and disconnected clients |
| Platform (16, real PostgreSQL) | Auto-registration, invalid messages, alerts opening/closing, per-machine thresholds, history, *last will*, WebSocket, health 503, alert filters, commands, hypertable on TimescaleDB |
| End to end (2, real Mosquitto) | Simulator → broker → platform → database, and a command delivered from the API to a device |

```bash
make test-unit    # no database or broker needed
make test         # needs PostgreSQL on TEST_DATABASE_URL
make test-e2e     # also uses a Mosquitto on localhost (MQTT_TEST_HOST)
```

GitHub Actions runs the firmware tests and **builds it for the ESP32**, lints the platform with ruff,
runs the platform tests on **Python 3.11, 3.12 and 3.13** against **real TimescaleDB and Mosquitto**
(failing under 85% coverage), and brings the whole Docker Compose stack up until every healthcheck
is green before smoke-testing the API.

## Project structure

```text
monitoramento-iot/
├── firmware/                 # ESP32 (PlatformIO, Arduino framework)
│   ├── src/main.cpp          # Wi-Fi, MQTT, sampling loop, remote commands
│   ├── lib/Sensores/         # pure sensor conversion functions
│   └── test/                 # Unity tests run on the PC
├── plataforma/               # Python platform (FastAPI)
│   ├── plataforma/
│   │   ├── app.py            # REST API, WebSocket, dashboard
│   │   ├── ingestao.py       # MQTT ingestion
│   │   ├── alertas.py        # hysteresis alert evaluator
│   │   ├── banco.py          # async psycopg repository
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
