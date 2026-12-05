from pipeline.glosario import Glosario
from pipeline.roadmap import Roadmap, RoadmapNode
from pipeline.run_roadmap import run


def _nodo(slug: str) -> RoadmapNode:
    return RoadmapNode(
        slug=slug, tipo="concepto", nombre=slug.upper(),
        resuelve="algo", dominado_cuando="podés hacer algo", nivel=0,
    )


def test_run_devuelve_la_cantidad_de_nodos(db_conn):
    assert run(db_conn, Roadmap(nodes=[_nodo("a"), _nodo("b")]), Glosario(terminos=[])) == 2


def test_run_es_idempotente(db_conn):
    roadmap = Roadmap(nodes=[_nodo("a")])
    run(db_conn, roadmap, Glosario(terminos=[]))
    run(db_conn, roadmap, Glosario(terminos=[]))
    with db_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM roadmap_node")
        assert cur.fetchone()[0] == 1


class _LLMRoto:
    def draft_route_blurb(self, **kwargs):
        raise RuntimeError("sin red")


class _ConnQueRevientaEnBlurbs:
    """Un error de base adentro de blurbs (no del LLM) tampoco tumba la corrida."""
    def __init__(self, real):
        self._real = real
        self.cursores = 0

    def transaction(self):
        return self._real.transaction()

    def cursor(self):
        self.cursores += 1
        if self.cursores > 2:  # el primero es sync_roadmap, el segundo es sync_glosario
            raise RuntimeError("base caída")
        return self._real.cursor()


def test_run_sin_llm_sincroniza_y_no_genera_parrafos(db_conn):
    roadmap = Roadmap(nodes=[_nodo("a")])
    assert run(db_conn, roadmap, Glosario(terminos=[])) == 1
    with db_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM roadmap_route_blurb")
        assert cur.fetchone()[0] == 0


def test_un_llm_roto_no_tumba_la_corrida(db_conn):
    from pipeline.roadmap import Objetivo, PuntoDePartida
    roadmap = Roadmap(
        nodes=[_nodo("a")],
        objetivos=[Objetivo(slug="o", nombre="o", descripcion="", metas=["a"], reto_ausente="sin reto")],
        puntos_de_partida=[PuntoDePartida(slug="p", nombre="p", descripcion="")],
    )
    assert run(db_conn, roadmap, Glosario(terminos=[]), llm=_LLMRoto()) == 1


def test_un_error_de_base_en_blurbs_no_tumba_la_corrida(db_conn):
    roadmap = Roadmap(nodes=[_nodo("a")])
    assert run(_ConnQueRevientaEnBlurbs(db_conn), roadmap, Glosario(terminos=[]), llm=_LLMRoto()) == 1


def test_run_sincroniza_el_glosario(db_conn):
    from pipeline.glosario import GlossarySource, GlossaryTerm

    roadmap = Roadmap(nodes=[_nodo("a")], niveles={0: "Base"})
    glosario = Glosario(terminos=[GlossaryTerm(
        slug="xcom", termino="XCom", definicion="algo", nivel=0,
        fuentes=[GlossarySource(url="https://x.dev", por_que="oficial")],
    )])
    run(db_conn, roadmap, glosario)
    with db_conn.cursor() as cur:
        cur.execute("SELECT slug FROM glossary_term")
        assert cur.fetchall() == [("xcom",)]


def test_si_el_glosario_falla_la_ruta_no_queda_a_medias(db_conn, monkeypatch):
    import pipeline.run_roadmap as mod

    run(db_conn, Roadmap(nodes=[_nodo("a")]), Glosario(terminos=[]))

    def _revienta(conn, glosario):
        raise RuntimeError("corte de conexión")

    monkeypatch.setattr(mod, "sync_glosario", _revienta)
    try:
        run(db_conn, Roadmap(nodes=[_nodo("b")]), Glosario(terminos=[]))
    except RuntimeError:
        pass
    with db_conn.cursor() as cur:
        cur.execute("SELECT slug FROM roadmap_node")
        assert cur.fetchall() == [("a",)]
