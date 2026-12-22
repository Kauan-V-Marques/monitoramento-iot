"""PostgreSQL/TimescaleDB access with async psycopg 3."""

import logging
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from importlib import resources

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from plataforma import agregacao
from plataforma.agregacao import Motor
from plataforma.alertas import Evento, TipoAlerta
from plataforma.modelos import Leitura

log = logging.getLogger("plataforma.banco")


class Repositorio:
    """Every query the platform runs, behind a small async connection pool."""

    def __init__(self, url: str):
        self.url = url
        self.pool = AsyncConnectionPool(
            url, min_size=1, max_size=10, open=False, kwargs={"row_factory": dict_row}
        )
        self.motor = Motor(timescale=False)

    async def abrir(self) -> None:
        """Open the pool, apply ``banco.sql`` and set up the minute aggregate for the engine found."""
        await self.pool.open(wait=True)
        script = resources.files("plataforma").joinpath("banco.sql").read_text(encoding="utf-8")
        async with self.pool.connection() as conn:
            await conn.execute(script)
        self.motor = await self._preparar_agregacao()
        log.info("armazenamento: %s (compressão: %s)", self.motor.nome, self.motor.compressao)

    async def _preparar_agregacao(self) -> Motor:
        async with await psycopg.AsyncConnection.connect(self.url, autocommit=True) as conn:
            timescale = await (
                await conn.execute("SELECT 1 FROM pg_extension WHERE extname = 'timescaledb'")
            ).fetchone()
            if not timescale:
                await conn.execute(agregacao.VIEW_POSTGRES)
                return Motor(timescale=False)

            for comando in agregacao.TIMESCALE:
                await conn.execute(comando)
            # Changing the compression settings fails once chunks are compressed: configure it once
            ja_comprime = await (
                await conn.execute(
                    """
                    SELECT compression_enabled FROM timescaledb_information.hypertables
                     WHERE hypertable_name = 'leituras'
                    """
                )
            ).fetchone()
            if not ja_comprime or not ja_comprime[0]:
                for comando in agregacao.TIMESCALE_COMPRESSAO:
                    await conn.execute(comando)
            return Motor(timescale=True, compressao=True)

    async def fechar(self) -> None:
        await self.pool.close()

    async def registrar(self, leitura: Leitura) -> dict:
        """Store the reading (registering the machine the first time) and return its thresholds."""
        async with self.pool.connection() as conn:
            maquina = await (
                await conn.execute(
                    """
                    INSERT INTO maquinas (id, nome, online, visto_em) VALUES (%(id)s, %(id)s, true, %(tempo)s)
                    ON CONFLICT (id) DO UPDATE SET online = true, visto_em = EXCLUDED.visto_em
                    RETURNING id, limite_temperatura_c, limite_vibracao_g, limite_corrente_a
                    """,
                    {"id": leitura.maquina, "tempo": leitura.instante()},
                )
            ).fetchone()
            await conn.execute(
                """
                INSERT INTO leituras (tempo, maquina_id, temperatura_c, vibracao_rms_g, corrente_a, rpm)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (
                    leitura.instante(),
                    leitura.maquina,
                    leitura.temperatura_c,
                    leitura.vibracao_rms_g,
                    leitura.corrente_a,
                    leitura.rpm,
                ),
            )
        return maquina

    async def registrar_evento(self, evento: Evento, quando: datetime) -> None:
        """Open or close an alert row (the partial unique index allows one open alert per type)."""
        async with self.pool.connection() as conn:
            if evento.abriu:
                await conn.execute(
                    """
                    INSERT INTO alertas (maquina_id, tipo, valor, limite, inicio) VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (maquina_id, tipo) WHERE fim IS NULL DO NOTHING
                    """,
                    (evento.maquina, evento.tipo.value, evento.valor, evento.limite, quando),
                )
            else:
                await conn.execute(
                    "UPDATE alertas SET fim = %s WHERE maquina_id = %s AND tipo = %s AND fim IS NULL",
                    (quando, evento.maquina, evento.tipo.value),
                )

    async def definir_online(self, maquina: str, online: bool) -> bool:
        """Update the online flag; returns False when the machine was never seen."""
        async with self.pool.connection() as conn:
            cursor = await conn.execute("UPDATE maquinas SET online = %s WHERE id = %s", (online, maquina))
            return cursor.rowcount > 0

    async def verificar(self) -> bool:
        """True when the database answers a trivial query (used by the health check)."""
        try:
            async with self.pool.connection(timeout=2) as conn:
                await conn.execute("SELECT 1")
        except (psycopg.Error, TimeoutError) as erro:
            log.warning("banco indisponível: %s", erro)
            return False
        return True

    async def alertas_abertos(self) -> list[tuple[str, TipoAlerta]]:
        async with self.pool.connection() as conn:
            linhas = await (
                await conn.execute("SELECT maquina_id, tipo FROM alertas WHERE fim IS NULL")
            ).fetchall()
        return [(linha["maquina_id"], TipoAlerta(linha["tipo"])) for linha in linhas]

    async def maquinas(self) -> list[dict]:
        """Each machine with its latest reading and the number of open alerts."""
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                """
                SELECT m.*, u.temperatura_c, u.vibracao_rms_g, u.corrente_a, u.rpm,
                       (SELECT count(*) FROM alertas a
                         WHERE a.maquina_id = m.id AND a.fim IS NULL) AS alertas_abertos
                  FROM maquinas m
                  LEFT JOIN LATERAL (
                      SELECT * FROM leituras l WHERE l.maquina_id = m.id ORDER BY l.tempo DESC LIMIT 1
                  ) u ON true
                 ORDER BY m.id
                """
            )
            return await cursor.fetchall()

    async def maquina(self, maquina_id: str) -> dict | None:
        async with self.pool.connection() as conn:
            cursor = await conn.execute("SELECT * FROM maquinas WHERE id = %s", (maquina_id,))
            return await cursor.fetchone()

    async def definir_limites(
        self,
        maquina_id: str,
        temperatura: float,
        vibracao: float,
        corrente: float | None = None,
        mudar_corrente: bool = False,
    ) -> dict | None:
        """Update the thresholds; the current limit only changes when ``mudar_corrente`` is set."""
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                """
                UPDATE maquinas
                   SET limite_temperatura_c = %(temperatura)s,
                       limite_vibracao_g = %(vibracao)s,
                       limite_corrente_a = CASE WHEN %(mudar)s THEN %(corrente)s::real
                                                ELSE limite_corrente_a END
                 WHERE id = %(id)s
             RETURNING *
                """,
                {
                    "temperatura": temperatura,
                    "vibracao": vibracao,
                    "corrente": corrente,
                    "mudar": mudar_corrente,
                    "id": maquina_id,
                },
            )
            return await cursor.fetchone()

    async def historico(self, maquina_id: str, minutos: int, segundos_por_ponto: int) -> list[dict]:
        """Averages/maxima per bucket (``date_bin`` works on plain PostgreSQL and TimescaleDB)."""
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                """
                SELECT date_bin(make_interval(secs => %(passo)s), tempo, timestamptz '2000-01-01') AS tempo,
                       round(avg(temperatura_c)::numeric, 2)::float  AS temperatura_c,
                       round(max(vibracao_rms_g)::numeric, 3)::float AS vibracao_rms_g,
                       round(avg(corrente_a)::numeric, 2)::float     AS corrente_a,
                       round(avg(rpm)::numeric, 0)::float            AS rpm
                  FROM leituras
                 WHERE maquina_id = %(maquina)s AND tempo > now() - make_interval(mins => %(minutos)s)
                 GROUP BY 1
                 ORDER BY 1
                """,
                {"maquina": maquina_id, "minutos": minutos, "passo": segundos_por_ponto},
            )
            return await cursor.fetchall()

    async def alertas(
        self, apenas_abertos: bool = False, maquina: str | None = None, limite: int = 50
    ) -> list[dict]:
        """Most recent alerts first, optionally only open ones and/or a single machine."""
        filtros: list[sql.Composable] = []
        parametros: list[object] = []
        if apenas_abertos:
            filtros.append(sql.SQL("fim IS NULL"))
        if maquina:
            filtros.append(sql.SQL("maquina_id = %s"))
            parametros.append(maquina)
        where = sql.SQL("WHERE ") + sql.SQL(" AND ").join(filtros) if filtros else sql.SQL("")
        consulta = sql.SQL("SELECT * FROM alertas {} ORDER BY inicio DESC, id DESC LIMIT %s").format(where)
        async with self.pool.connection() as conn:
            cursor = await conn.execute(consulta, [*parametros, limite])
            return await cursor.fetchall()

    # --- analytics -------------------------------------------------------------------------------

    async def agregado(self, maquina_id: str, inicio: datetime, fim: datetime, passo_s: int) -> list[dict]:
        """Exact re-aggregation of the minute buckets into ``passo_s``-second buckets."""
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                """
                SELECT date_bin(make_interval(secs => %(passo)s), balde, timestamptz '2000-01-01') AS tempo,
                       sum(n)::int AS leituras,
                       round((sum(soma_temperatura) / nullif(sum(n_temperatura), 0))::numeric, 2)::float
                           AS temperatura_media,
                       min(min_temperatura)::float AS temperatura_min,
                       max(max_temperatura)::float AS temperatura_max,
                       round((sum(soma_vibracao) / sum(n))::numeric, 3)::float AS vibracao_media,
                       max(max_vibracao)::float AS vibracao_max,
                       round((sum(soma_corrente) / sum(n))::numeric, 2)::float AS corrente_media,
                       max(max_corrente)::float AS corrente_max,
                       round((sum(soma_rpm) / sum(n))::numeric, 0)::float AS rpm_medio,
                       round((100.0 * sum(n_operando) / sum(n))::numeric, 1)::float AS operando_pct
                  FROM leituras_1min
                 WHERE maquina_id = %(maquina)s AND balde >= %(inicio)s AND balde < %(fim)s
                 GROUP BY 1
                 ORDER BY 1
                """,
                {"maquina": maquina_id, "inicio": inicio, "fim": fim, "passo": passo_s},
            )
            return await cursor.fetchall()

    async def indicadores(self, maquina_id: str, inicio: datetime, fim: datetime) -> dict:
        """Operational KPIs of one machine over a window (see the README for the definitions)."""
        parametros = {"maquina": maquina_id, "inicio": inicio, "fim": fim}
        async with self.pool.connection() as conn:
            leituras = await (
                await conn.execute(
                    """
                    SELECT count(*)::int AS leituras,
                           min(tempo) AS primeira,
                           max(tempo) AS ultima,
                           round(avg(temperatura_c)::numeric, 2)::float AS temperatura_media,
                           percentile_cont(0.95) WITHIN GROUP (ORDER BY temperatura_c) AS temperatura_p95,
                           max(temperatura_c)::float AS temperatura_max,
                           round(avg(vibracao_rms_g)::numeric, 3)::float AS vibracao_media,
                           percentile_cont(0.95) WITHIN GROUP (ORDER BY vibracao_rms_g) AS vibracao_p95,
                           max(vibracao_rms_g)::float AS vibracao_max,
                           round(avg(corrente_a)::numeric, 2)::float AS corrente_media
                      FROM leituras
                     WHERE maquina_id = %(maquina)s AND tempo >= %(inicio)s AND tempo < %(fim)s
                    """,
                    parametros,
                )
            ).fetchone()
            # Minutes observed / running and the integral of the current (A·h) from the minute buckets
            minutos = await (
                await conn.execute(
                    """
                    SELECT count(*)::int AS com_dados,
                           count(*) FILTER (WHERE n_operando * 2 > n)::int AS operando,
                           coalesce(sum(soma_corrente / n) / 60.0, 0)::float AS ampere_hora
                      FROM leituras_1min
                     WHERE maquina_id = %(maquina)s AND balde >= %(inicio)s AND balde < %(fim)s
                    """,
                    parametros,
                )
            ).fetchone()
            alertas = await (
                await conn.execute(
                    """
                    SELECT count(*)::int AS total,
                           count(*) FILTER (WHERE fim IS NULL)::int AS abertos,
                           count(*) FILTER (WHERE tipo = 'temperatura')::int AS temperatura,
                           count(*) FILTER (WHERE tipo = 'vibracao')::int AS vibracao,
                           count(*) FILTER (WHERE tipo = 'corrente')::int AS corrente,
                           round((extract(epoch FROM avg(fim - inicio)) / 60)::numeric, 1)::float AS mttr_min,
                           round((extract(epoch FROM sum(
                               least(coalesce(fim, now()), %(fim)s) - greatest(inicio, %(inicio)s)
                           )) / 60)::numeric, 1)::float AS tempo_em_alerta_min
                      FROM alertas
                     WHERE maquina_id = %(maquina)s AND inicio < %(fim)s
                       AND (fim IS NULL OR fim >= %(inicio)s)
                    """,
                    parametros,
                )
            ).fetchone()
        return {"leituras": leituras, "minutos": minutos, "alertas": alertas}

    async def anomalias(
        self, maquina_id: str, inicio: datetime, janela: int, limiar_z: float, minimo: int
    ) -> list[dict]:
        """Readings whose z-score against the previous ``janela`` readings exceeds ``limiar_z``.

        A rolling mean/standard deviation per variable comes from window functions; the current
        reading is excluded from its own baseline (``1 PRECEDING``) so a spike cannot hide itself.
        """
        janela_sql = sql.Literal(int(janela))
        consulta = sql.SQL(
            """
            WITH base AS (
                SELECT tempo, temperatura_c, vibracao_rms_g, corrente_a,
                       count(*)                      OVER w AS amostras,
                       avg(temperatura_c)            OVER w AS media_temperatura,
                       stddev_samp(temperatura_c)    OVER w AS desvio_temperatura,
                       avg(vibracao_rms_g)           OVER w AS media_vibracao,
                       stddev_samp(vibracao_rms_g)   OVER w AS desvio_vibracao,
                       avg(corrente_a)               OVER w AS media_corrente,
                       stddev_samp(corrente_a)       OVER w AS desvio_corrente
                  FROM leituras
                 WHERE maquina_id = %(maquina)s AND tempo >= %(inicio)s
                WINDOW w AS (ORDER BY tempo ROWS BETWEEN {janela} PRECEDING AND 1 PRECEDING)
            )
            SELECT b.tempo, v.variavel, v.valor::float AS valor,
                   round(v.media::numeric, 3)::float AS media,
                   round(v.desvio::numeric, 3)::float AS desvio,
                   round(((v.valor - v.media) / v.desvio)::numeric, 2)::float AS z
              FROM base b
             CROSS JOIN LATERAL (VALUES
                   ('temperatura_c', b.temperatura_c, b.media_temperatura, b.desvio_temperatura),
                   ('vibracao_rms_g', b.vibracao_rms_g, b.media_vibracao, b.desvio_vibracao),
                   ('corrente_a', b.corrente_a, b.media_corrente, b.desvio_corrente)
             ) AS v (variavel, valor, media, desvio)
             WHERE b.amostras >= %(minimo)s AND v.desvio > 0
               AND abs((v.valor - v.media) / v.desvio) > %(limiar)s
             ORDER BY b.tempo, v.variavel
            """
        ).format(janela=janela_sql)
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                consulta, {"maquina": maquina_id, "inicio": inicio, "minimo": minimo, "limiar": limiar_z}
            )
            return await cursor.fetchall()

    async def resumo(self) -> dict:
        """Fleet overview for the dashboard header and for capacity planning."""
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                """
                SELECT (SELECT count(*) FROM maquinas)::int AS maquinas,
                       (SELECT count(*) FROM maquinas WHERE online)::int AS online,
                       (SELECT count(*) FROM maquinas
                         WHERE visto_em IS NULL OR visto_em < now() - interval '5 minutes')::int
                           AS silenciosas,
                       (SELECT count(*) FROM alertas WHERE fim IS NULL)::int AS alertas_abertos,
                       (SELECT count(*) FROM alertas WHERE inicio > now() - interval '24 hours')::int
                           AS alertas_24h,
                       (SELECT count(*) FROM leituras WHERE tempo > now() - interval '1 hour')::int
                           AS leituras_1h,
                       (SELECT round(count(*) / 5.0, 1) FROM leituras
                         WHERE tempo > now() - interval '5 minutes')::float AS leituras_por_minuto
                """
            )
            return await cursor.fetchone()

    async def exportar_csv(self, maquina_id: str, inicio: datetime, fim: datetime) -> AsyncIterator[bytes]:
        """Stream raw readings as CSV straight from PostgreSQL (``COPY ... TO STDOUT``).

        Nothing is buffered in Python, so a month of data costs the same memory as a minute.
        COPY takes no bind parameters: values are embedded with ``sql.Literal`` (safely quoted).
        """
        copia = sql.SQL(
            """
            COPY (
                SELECT tempo, maquina_id, temperatura_c, vibracao_rms_g, corrente_a, rpm
                  FROM leituras
                 WHERE maquina_id = {maquina} AND tempo >= {inicio} AND tempo < {fim}
                 ORDER BY tempo
            ) TO STDOUT WITH (FORMAT csv, HEADER true)
            """
        ).format(maquina=sql.Literal(maquina_id), inicio=sql.Literal(inicio), fim=sql.Literal(fim))
        async with self.pool.connection() as conn, conn.cursor().copy(copia) as copy:
            async for bloco in copy:
                yield bytes(bloco)

    async def aplicar_retencao(self, dias: int) -> dict:
        """Delete raw readings (and closed alerts) older than ``dias`` days.

        On TimescaleDB whole chunks are dropped (instant, no table bloat); the minute aggregate is
        kept, so long-term downsampled history survives the raw retention.
        """
        limite = timedelta(days=dias)
        async with self.pool.connection() as conn:
            if self.motor.timescale:
                cursor = await conn.execute(
                    "SELECT drop_chunks('leituras', older_than => %s::interval)", (limite,)
                )
                removidas = {"chunks_leituras": len(await cursor.fetchall())}
            else:
                cursor = await conn.execute("DELETE FROM leituras WHERE tempo < now() - %s", (limite,))
                removidas = {"leituras": cursor.rowcount}
            cursor = await conn.execute(
                "DELETE FROM alertas WHERE fim IS NOT NULL AND fim < now() - %s", (limite,)
            )
            removidas["alertas"] = cursor.rowcount
        return removidas
