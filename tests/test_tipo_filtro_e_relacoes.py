"""Tipo do valor do filtro e relações escritas só com nomes de tabela.

Esquema genérico (pedidos, clientes, vendedores), sem dados dos bancos do
trabalho. Cobre o falso sucesso em que um nome é comparado com uma chave
estrangeira numérica, e a relação "tabela -> tabela" sem coluna.
"""

import unittest

from src.agente.relacionamentos import planejar_relacoes
from src.agente.validacao_mapeamento import resolver_mapeamento


def _c(nome, tipo):
    return {"nome": nome, "tipo": tipo}


ESTRUTURA = {
    "tabelas": {
        "clientes": {"colunas": [_c("id", "int"), _c("nome", "varchar(80)")]},
        "vendedores": {"colunas": [_c("id", "int unsigned"), _c("nome", "varchar(80)")]},
        "pedidos": {"colunas": [_c("id", "int"), _c("cliente_id", "int"), _c("vendedor_id", "int"),
                                _c("indicado_por_id", "int"), _c("total", "decimal(10,2)"),
                                _c("data_pedido", "date"), _c("codigo", "varchar(20)")]},
    },
    "relacionamentos": [
        {"origem": "pedidos.cliente_id", "destino": "clientes.id"},
        {"origem": "pedidos.indicado_por_id", "destino": "clientes.id"},
        {"origem": "pedidos.vendedor_id", "destino": "vendedores.id"},
    ],
}


def _req(filtros, campos=("total do pedido",)):
    return {"entidade": "pedidos", "campos": list(campos), "filtros": filtros,
            "agrupamento": [], "agregacoes": []}


def _cand(filtros, relacoes, campos=("pedidos.total",)):
    return {"tabelas_identificadas": ["pedidos"], "campos_solicitados": list(campos),
            "filtros": filtros, "relacionamentos_necessarios": relacoes,
            "status": "sucesso", "observacoes": ""}


def _f(chave, campo, valor, operador="="):
    return {"chave_pedida": chave, "campo": campo, "operador": operador, "valor": valor}


class TesteTipoDoFiltro(unittest.TestCase):
    def test_texto_em_fk_com_destino_de_varias_colunas_de_texto_e_recusado(self):
        # clientes tem duas colunas de texto: não há como escolher sozinho.
        estrutura = {**ESTRUTURA, "tabelas": {**ESTRUTURA["tabelas"], "clientes": {"colunas": [
            _c("id", "int"), _c("nome", "varchar(80)"), _c("email", "varchar(80)")]}}}
        req = _req({"cliente": "Ana"})
        cand = _cand([_f("cliente", "pedidos.cliente_id", "Ana")],
                     [{"origem": "pedidos.cliente_id", "destino": "clientes.id"}])
        with self.assertRaises(ValueError) as ctx:
            resolver_mapeamento(cand, req, estrutura)
        mensagem = str(ctx.exception)
        self.assertIn("pedidos.cliente_id é numérica", mensagem)
        self.assertIn("clientes.id", mensagem)

    def test_texto_em_fk_com_destino_de_uma_coluna_de_texto_e_corrigido(self):
        req = _req({"vendedor": "Ana"})
        cand = _cand([_f("vendedor", "pedidos.vendedor_id", "Ana")],
                     [{"origem": "pedidos.vendedor_id", "destino": "vendedores.id"}])
        saida = resolver_mapeamento(cand, req, ESTRUTURA)
        self.assertEqual(saida["filtros"][0]["campo"], "vendedores.nome")

    def test_texto_em_coluna_numerica_comum_e_recusado(self):
        req = _req({"total": "alto"})
        cand = _cand([_f("total", "pedidos.total", "alto")], [])
        with self.assertRaises(ValueError) as ctx:
            resolver_mapeamento(cand, req, ESTRUTURA)
        self.assertIn("pedidos.total é numérica", str(ctx.exception))

    def test_texto_na_coluna_de_texto_relacionada_e_aceito(self):
        req = _req({"vendedor": "Ana"})
        cand = _cand([_f("vendedor", "vendedores.nome", "Ana")],
                     [{"origem": "pedidos.vendedor_id", "destino": "vendedores.id"}])
        saida = resolver_mapeamento(cand, req, ESTRUTURA)
        self.assertEqual(saida["filtros"][0]["campo"], "vendedores.nome")

    def test_numero_em_coluna_numerica_e_aceito(self):
        req = _req({"total": 100})
        cand = _cand([_f("total", "pedidos.total", 100, ">")], [])
        saida = resolver_mapeamento(cand, req, ESTRUTURA)
        self.assertEqual(saida["filtros"][0]["valor"], 100)

    def test_texto_numerico_em_coluna_numerica_e_aceito(self):
        req = _req({"total": "150.50"})
        cand = _cand([_f("total", "pedidos.total", "150.50", ">")], [])
        resolver_mapeamento(cand, req, ESTRUTURA)

    def test_catalogo_sem_tipo_nao_e_checado(self):
        sem_tipo = {"tabelas": {t: {"colunas": [{"nome": c["nome"]} for c in d["colunas"]]}
                                for t, d in ESTRUTURA["tabelas"].items()},
                    "relacionamentos": ESTRUTURA["relacionamentos"]}
        req = _req({"total": "alto"})
        cand = _cand([_f("total", "pedidos.total", "alto")], [])
        resolver_mapeamento(cand, req, sem_tipo)


class TesteRelacaoSemColuna(unittest.TestCase):
    REQ = _req({}, campos=("total do pedido", "nome do vendedor"))

    def test_completa_quando_ha_uma_unica_fk(self):
        usadas, relacoes = planejar_relacoes(
            {"pedidos", "vendedores"}, [{"origem": "pedidos", "destino": "vendedores"}],
            ESTRUTURA, self.REQ)
        self.assertEqual(
            [(r["origem"], r["destino"]) for r in relacoes],
            [("pedidos.vendedor_id", "vendedores.id")])

    def test_varias_fks_descarta_proposta_e_planejamento_decide(self):
        # Sem coluna, a proposta não escolhe entre cliente_id e indicado_por_id.
        # O planejamento usa a chave neutra (cliente_id), pois o pedido não cita
        # o papel "indicado por".
        _, relacoes = planejar_relacoes(
            {"pedidos", "clientes"}, [{"origem": "pedidos", "destino": "clientes"}],
            ESTRUTURA, _req({}, campos=("total do pedido", "nome do cliente")))
        self.assertEqual([(r["origem"], r["destino"]) for r in relacoes],
                         [("pedidos.cliente_id", "clientes.id")])

    def test_tabelas_sem_fk_direta_descarta_proposta(self):
        _, relacoes = planejar_relacoes(
            {"pedidos", "clientes", "vendedores"},
            [{"origem": "clientes", "destino": "vendedores"}],
            ESTRUTURA, _req({}, campos=("total do pedido", "nome do cliente", "nome do vendedor")))
        self.assertEqual(sorted((r["origem"], r["destino"]) for r in relacoes),
                         [("pedidos.cliente_id", "clientes.id"),
                          ("pedidos.vendedor_id", "vendedores.id")])


if __name__ == "__main__":
    unittest.main()
