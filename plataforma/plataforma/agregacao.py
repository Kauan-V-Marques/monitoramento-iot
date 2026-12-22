"""Downsampling, compression and retention of the time series.

``leituras_1min`` holds one row per machine and minute with *sums and counts* (not averages), so
any coarser bucket (5 min, 1 h, 1 day) can be re-aggregated exactly: ``sum(soma) / sum(n)``.

- **TimescaleDB**: ``leituras_1min`` is a *continuous aggregate* refreshed by a background policy,
  with real-time aggregation on (``materialized_only = false``) so the newest minute is always
  visible. Raw chunks are compressed after a week (segmented by machine). Retention drops raw
  chunks only; the minute aggregate keeps the long-term history.
- **Plain PostgreSQL**: the same name is a regular view over ``leituras`` (computed on read), so
  the API and its SQL are identical on both engines.
"""

from dataclasses import dataclass

# Same columns on both engines; the bucket is aligned to whole minutes in both cases
_COLUNAS = """
    maquina_id,
    count(*)                          AS n,
    count(temperatura_c)              AS n_temperatura,
    sum(temperatura_c)                AS soma_temperatura,
    min(temperatura_c)                AS min_temperatura,
    max(temperatura_c)                AS max_temperatura,
    sum(vibracao_rms_g)               AS soma_vibracao,
    max(vibracao_rms_g)               AS max_vibracao,
    sum(corrente_a)                   AS soma_corrente,
    max(corrente_a)                   AS max_corrente,
    sum(rpm)                          AS soma_rpm,
    count(*) FILTER (WHERE rpm > 0)   AS n_operando
"""

VIEW_POSTGRES = f"""
CREATE OR REPLACE VIEW leituras_1min AS
SELECT date_bin(interval '1 minute', tempo, timestamptz '2000-01-01') AS balde, {_COLUNAS}
  FROM leituras
 GROUP BY 1, maquina_id
"""

# Each statement runs on its own (autocommit): continuous aggregates and policies are not meant
# to be created inside a larger transaction
TIMESCALE = [
    f"""
    CREATE MATERIALIZED VIEW IF NOT EXISTS leituras_1min
    WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
    SELECT time_bucket(interval '1 minute', tempo) AS balde, {_COLUNAS}
      FROM leituras
     GROUP BY 1, maquina_id
    WITH NO DATA
    """,
    """
    SELECT add_continuous_aggregate_policy('leituras_1min',
        start_offset => interval '3 days', end_offset => interval '1 minute',
        schedule_interval => interval '1 minute', if_not_exists => true)
    """,
]

TIMESCALE_COMPRESSAO = [
    "ALTER TABLE leituras SET (timescaledb.compress, timescaledb.compress_segmentby = 'maquina_id')",
    "SELECT add_compression_policy('leituras', compress_after => interval '7 days', if_not_exists => true)",
]

# API name -> seconds; every bucket is a whole number of minutes (the aggregate's granularity)
INTERVALOS: dict[str, int] = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "1h": 3600,
    "6h": 6 * 3600,
    "1d": 86400,
}


@dataclass(frozen=True)
class Motor:
    """Which storage features the connected database offers."""

    timescale: bool
    compressao: bool = False

    @property
    def nome(self) -> str:
        return "timescaledb" if self.timescale else "postgresql"
