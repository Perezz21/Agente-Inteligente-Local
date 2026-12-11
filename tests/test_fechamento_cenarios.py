"""Correções gerais encontradas ao simular cenários de outros esquemas.

Esquema genérico (filme, idioma, genero, filme_genero, pedido) com duas
chaves para a mesma tabela, tabela intermediária e chave primária "id".
"""

import unittest

from src.agente.sql_generator import _contagem_na_coluna_declarada
from src.agente.validacao_mapeamento import resolver_mapeamento


def _t(*colunas):
    return {"colunas": [{"nome": n, "tipo": t, "chave": "PRI" if i == 0 else ""}
                        for i, (n, t) in enumerate(colunas)]}


ESTRUTURA = {
    "tabelas": {
        "filme": _t(("filme_id", "int"), ("titulo", "varchar(100)"), ("descricao", "text"),
                    ("idioma_id", "int"), ("idioma_original_id", "int")),
        "idioma": _t(("idioma_id", "int"), ("descricao", "varchar(40)")),
        "genero": _t(("genero_id", "int"), ("nome", "varchar(40)")),
        "filme_genero": _t(("filme_id", "int"), ("genero_id", "int")),
        "pedido": _t(("id", "int"), ("situacao", "varchar(20)")),
    },
    "relacionamentos": [
        {"origem": "filme.idioma_id", "destino": "idioma.idioma_id"},
        {"origem": "filme.idioma_original_id", "destino": "idioma.idioma_id"},
        {"origem": "filme_genero.filme_id", "destino": "filme.filme_id"},
        {"origem": "filme_genero.genero_id", "destino": "genero.genero_id"},
    ],
}


def _req(entidade, campos, filtros=None):
    return {"entidade": entidade, "campos": campos, "filtros": filtros or {},
            "agrupamento": [], "agregacoes": []}


def _cand(campos, filtros=(), relacoes=()):
    return {"tabelas_identificadas": sorted({c.split(".")[0] for c in campos}),
            "campos_solicitados": list(campos),
            "filtros": [{"chave_pedida": a, "campo": b, "operador": "=", "valor": c}
                        for a, b, c in filtros],
            "relacionamentos_necessarios": [{"origem": o, "destino": d} for o, d in relacoes],
            "status": "sucesso", "observacoes": ""}


class TesteAtributoDaPrimeiraTabelaCitada(unittest.TestCase):
    def test_atributo_pertence_a_primeira_tabela_citada(self):
        req = _req("filmes", ["título do filme", "descrição do idioma do filme"])
        saida = resolver_mapeamento(
            _cand(["filme.titulo", "idioma.descricao"],
                  relacoes=[("filme.idioma_id", "idioma.idioma_id")]), req, ESTRUTURA)
        self.assertEqual(saida["campos_solicitados"], ["filme.titulo", "idioma.descricao"])

    def test_coluna_da_outra_tabela_citada_e_recusada(self):
        req = _req("filmes", ["título do filme", "descrição do idioma do filme"])
        with self.assertRaises(ValueError):
            resolver_mapeamento(_cand(["filme.titulo", "filme.descricao"]), req, ESTRUTURA)


class TesteMensagemComColunasDaTabelaCitada(unittest.TestCase):
    def test_filtro_na_coluna_errada_de_outra_tabela_sugere_coluna_de_texto(self):
        # A coluna escolhida não é FK para a tabela citada: não há correção
        # automática, e a mensagem lista as colunas de texto de genero.
        req = _req("filmes", ["título do filme"], {"genero": "Drama"})
        with self.assertRaises(ValueError) as ctx:
            resolver_mapeamento(
                _cand(["filme.titulo"], [("genero", "filme.titulo", "Drama")]),
                req, ESTRUTURA)
        self.assertIn("genero.nome", str(ctx.exception))

    def test_texto_na_fk_da_intermediaria_vai_para_coluna_de_texto_unica(self):
        req = _req("filmes", ["título do filme"], {"genero": "Drama"})
        saida = resolver_mapeamento(
            _cand(["filme.titulo"], [("genero", "filme_genero.genero_id", "Drama")],
                  [("filme_genero.genero_id", "filme.filme_id")]),  # par inexistente: ignorado
            req, ESTRUTURA)
        self.assertEqual(saida["filtros"][0]["campo"], "genero.nome")
        self.assertIn("ajustado de filme_genero.genero_id para genero.nome", saida["observacoes"])
        self.assertEqual(
            sorted((r["origem"], r["destino"]) for r in saida["relacionamentos_necessarios"]),
            [("filme_genero.filme_id", "filme.filme_id"),
             ("filme_genero.genero_id", "genero.genero_id")])

    def test_filtro_certo_passa_pela_intermediaria(self):
        req = _req("filmes", ["título do filme"], {"genero": "Drama"})
        saida = resolver_mapeamento(
            _cand(["filme.titulo"], [("genero", "genero.nome", "Drama")]), req, ESTRUTURA)
        self.assertEqual(
            sorted((r["origem"], r["destino"]) for r in saida["relacionamentos_necessarios"]),
            [("filme_genero.filme_id", "filme.filme_id"),
             ("filme_genero.genero_id", "genero.genero_id")])


class TesteChavePrimariaPeloNomeDaTabela(unittest.TestCase):
    def test_nome_da_tabela_com_inteiro_aponta_chave_primaria(self):
        req = _req("pedidos", ["situação do pedido"], {"pedido": 101})
        saida = resolver_mapeamento(
            _cand(["pedido.situacao"], [("pedido", "pedido.id", 101)]), req, ESTRUTURA)
        self.assertEqual(saida["filtros"][0]["campo"], "pedido.id")

    def test_nome_da_tabela_com_texto_nao_aponta_chave_primaria(self):
        req = _req("pedidos", ["situação do pedido"], {"pedido": "abc"})
        with self.assertRaises(ValueError):
            resolver_mapeamento(
                _cand(["pedido.situacao"], [("pedido", "pedido.id", "abc")]), req, ESTRUTURA)


class TesteContagemComEstrela(unittest.TestCase):
    INTERP = {"campos_solicitados": ["pedido.situacao", "COUNT(pedido.id)"]}

    def test_count_estrela_vira_contagem_declarada(self):
        saida = _contagem_na_coluna_declarada(
            "SELECT pedido.situacao, COUNT(*) FROM pedido GROUP BY pedido.situacao", self.INTERP)
        self.assertIn("COUNT(pedido.id)", saida)
        self.assertNotIn("*", saida)

    def test_sem_contagem_declarada_nada_muda(self):
        consulta = "SELECT pedido.situacao, COUNT(*) FROM pedido GROUP BY pedido.situacao"
        self.assertEqual(
            _contagem_na_coluna_declarada(consulta, {"campos_solicitados": ["pedido.situacao"]}),
            consulta)


class TesteMensagemDeContexto(unittest.TestCase):
    def test_coluna_fora_do_contexto_lista_opcoes(self):
        estrutura = {
            "tabelas": {
                "item": _t(("id", "int"), ("quantidade", "int"), ("produto_id", "int")),
                "estoque": _t(("id", "int"), ("quantidade", "int")),
                "produto": _t(("id", "int"), ("nome", "varchar(40)")),
            },
            "relacionamentos": [{"origem": "item.produto_id", "destino": "produto.id"}],
        }
        req = _req("itens", ["quantidade"])
        with self.assertRaises(ValueError) as ctx:
            resolver_mapeamento(_cand(["estoque.quantidade"]), req, estrutura)
        self.assertIn("item.quantidade", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
