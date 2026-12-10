"""Papéis de chaves estrangeiras no planejamento de relacionamentos.

Casos observados no banco experimental com o qwen3.5:4b (cenários 09, 12 e
13): interpretações corretas eram recusadas como "caminho ambíguo". As regras
testadas aqui são genéricas; o catálogo do banco experimental só serve de
exemplo. Não acessam MySQL nem Ollama.
"""

import unittest

from src.agente.contrato_requisicao import compactar_requisicao_validada, validar_requisicao
from src.agente.validacao_mapeamento import resolver_mapeamento


def _colunas(*nomes):
    return [{"nome": nome} for nome in nomes]


ESTRUTURA = {
    "banco": "agente_experimental",
    "tabelas": {
        "municipios": {"colunas": _colunas("id", "nome", "uf", "regiao")},
        "rios": {"colunas": _colunas("id", "nome", "bacia_hidrografica",
                                     "municipio_referencia_id")},
        "medicoes": {"colunas": _colunas("id", "rio_id", "municipio_id", "data_medicao",
                                         "vazao_m3_s", "nivel_m")},
    },
    "relacionamentos": [
        {"origem": "medicoes.rio_id", "destino": "rios.id"},
        {"origem": "medicoes.municipio_id", "destino": "municipios.id"},
        {"origem": "rios.municipio_referencia_id", "destino": "municipios.id"},
    ],
}

DIRETA = {"origem": "medicoes.municipio_id", "destino": "municipios.id"}
REFERENCIA = {"origem": "rios.municipio_referencia_id", "destino": "municipios.id"}


def _filtro(chave, campo, operador, valor):
    return {"chave_pedida": chave, "campo": campo, "operador": operador, "valor": valor}


def _resolver(requisicao, campos, filtros, relacoes, tabelas):
    pedido = compactar_requisicao_validada(validar_requisicao(requisicao))
    candidato = {
        "tabelas_identificadas": tabelas, "campos_solicitados": campos,
        "filtros": filtros, "relacionamentos_necessarios": relacoes,
        "status": "sucesso", "observacoes": "",
    }
    return resolver_mapeamento(candidato, pedido, ESTRUTURA)


def _agregacao(campo, funcao, coluna, filtros):
    return {"entidade": "medições", "campos": [campo], "filtros": filtros,
            "agrupamento": [], "agregacoes": [{"funcao": funcao, "campo": coluna}]}


FILTROS_MEDICOES = [
    _filtro("municipio", "municipios.nome", "=", "Jataí"),
    _filtro("ano", "medicoes.data_medicao", "ANO_IGUAL", 2025),
]


class TestePapelComConectivo(unittest.TestCase):
    def test_municipio_de_referencia_identifica_a_fk(self):
        # "de" entre as palavras não impede reconhecer municipio_referencia_id.
        requisicao = {
            "entidade": "rios",
            "campos": ["nome do rio", "bacia hidrográfica", "nome do município de referência"],
            "filtros": {"municipio": "Jataí"}, "agrupamento": [], "agregacoes": [],
        }
        saida = _resolver(
            requisicao, ["rios.nome", "rios.bacia_hidrografica", "municipios.nome"],
            [_filtro("municipio", "municipios.nome", "=", "Jataí")],
            [REFERENCIA], ["rios", "municipios"],
        )
        self.assertEqual(saida["relacionamentos_necessarios"], [REFERENCIA])


class TesteFkDiretaComAgregacao(unittest.TestCase):
    def test_media_usa_a_fk_direta_da_entidade(self):
        requisicao = _agregacao("média do nível do rio", "AVG", "medicoes.nivel_m",
                                {"municipio": "Jataí", "ano": 2025})
        saida = _resolver(requisicao, ["AVG(medicoes.nivel_m)"], FILTROS_MEDICOES,
                          [DIRETA], ["medicoes", "municipios"])
        self.assertEqual(saida["relacionamentos_necessarios"], [DIRETA])

    def test_maximo_usa_a_fk_direta_da_entidade(self):
        requisicao = _agregacao("maior vazão", "MAX", "medicoes.vazao_m3_s",
                                {"municipio": "Jataí", "ano": 2025})
        saida = _resolver(requisicao, ["MAX(medicoes.vazao_m3_s)"], FILTROS_MEDICOES,
                          [DIRETA], ["medicoes", "municipios"])
        self.assertEqual(saida["relacionamentos_necessarios"], [DIRETA])

    def test_papel_do_caminho_alternativo_mantem_a_ambiguidade(self):
        # O pedido cita o papel da outra rota: escolher a FK direta seria arbitrário.
        requisicao = _agregacao("média do nível do rio", "AVG", "medicoes.nivel_m",
                                {"município de referência": "Jataí", "ano": 2025})
        filtros = [
            _filtro("município de referência", "municipios.nome", "=", "Jataí"),
            _filtro("ano", "medicoes.data_medicao", "ANO_IGUAL", 2025),
        ]
        with self.assertRaisesRegex(ValueError, "Caminho ambíguo"):
            _resolver(requisicao, ["AVG(medicoes.nivel_m)"], filtros,
                      [DIRETA], ["medicoes", "municipios"])


if __name__ == "__main__":
    unittest.main()
