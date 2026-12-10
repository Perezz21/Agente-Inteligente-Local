"""Valores escritos na consulta e agregações declaradas no contrato.

Casos observados com o qwen3.5:4b no banco experimental:
- cenário 12: o modelo escreveu 'Jataí' no SQL e mandou só [2025] como
  parâmetro, repetindo o mesmo SQL nas três tentativas;
- cenário 13: "maior vazão" foi associado a medicoes.vazao_m3_s sem MAX,
  embora o JSON declare {"funcao": "MAX", "campo": "medicoes.vazao_m3_s"}.
Não acessam MySQL nem Ollama.
"""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from src.agente.contrato_requisicao import compactar_requisicao_validada, validar_requisicao
from src.agente.sql_generator import (
    SQLGenerationError, SQLGenerator, _parametrizar_valores_de_filtros,
)
from src.agente.validacao_mapeamento import resolver_mapeamento


def _colunas(*nomes):
    return [{"nome": nome} for nome in nomes]


ESTRUTURA = {
    "banco": "agente_experimental",
    "tabelas": {
        "municipios": {"colunas": _colunas("id", "nome")},
        "medicoes": {"colunas": _colunas("id", "municipio_id", "data_medicao",
                                         "vazao_m3_s", "nivel_m")},
    },
    "relacionamentos": [{"origem": "medicoes.municipio_id", "destino": "municipios.id"}],
}

FILTROS = [
    {"chave_pedida": "municipio", "campo": "municipios.nome", "operador": "=", "valor": "Jataí"},
    {"chave_pedida": "ano", "campo": "medicoes.data_medicao", "operador": "ANO_IGUAL",
     "valor": 2025},
]

INTERPRETACAO = {
    "tabelas_identificadas": ["medicoes", "municipios"],
    "campos_solicitados": ["AVG(medicoes.nivel_m)"],
    "filtros": FILTROS,
    "relacionamentos_necessarios": [
        {"origem": "medicoes.municipio_id", "destino": "municipios.id"}],
    "status": "sucesso", "observacoes": "",
}

JUNCAO = ("SELECT AVG(medicoes.nivel_m) FROM medicoes INNER JOIN municipios "
          "ON medicoes.municipio_id = municipios.id ")
COM_LITERAL = JUNCAO + "WHERE municipios.nome = 'Jataí' AND YEAR(medicoes.data_medicao) = %s"


class TesteValorEscritoNaConsulta(unittest.TestCase):
    def test_troca_valor_aprovado_por_marcador(self):
        consulta, parametros = _parametrizar_valores_de_filtros(
            COM_LITERAL, [2025], INTERPRETACAO)
        self.assertNotIn("Jataí", consulta)
        self.assertEqual(consulta.count("%s"), 2)
        self.assertEqual(parametros, ["Jataí", 2025])

    def test_nao_troca_valor_diferente_do_filtro(self):
        consulta = COM_LITERAL.replace("'Jataí'", "'Rio Verde'")
        self.assertEqual(
            _parametrizar_valores_de_filtros(consulta, [2025], INTERPRETACAO),
            (consulta, [2025]))

    def test_nao_troca_valor_de_tipo_diferente(self):
        consulta = (JUNCAO + "WHERE municipios.nome = %s "
                    "AND YEAR(medicoes.data_medicao) = '2025'")
        self.assertEqual(
            _parametrizar_valores_de_filtros(consulta, ["Jataí"], INTERPRETACAO),
            (consulta, ["Jataí"]))

    def test_nao_troca_valor_em_outra_coluna(self):
        consulta = JUNCAO + "WHERE medicoes.id = 'Jataí' AND YEAR(medicoes.data_medicao) = %s"
        self.assertEqual(
            _parametrizar_valores_de_filtros(consulta, [2025], INTERPRETACAO),
            (consulta, [2025]))

    def test_validador_explica_valor_escrito(self):
        with self.assertRaisesRegex(SQLGenerationError, "municipios.nome.*%s"):
            SQLGenerator._validate_query(
                COM_LITERAL.replace("'Jataí'", "'Rio Verde'"), [2025],
                ESTRUTURA, INTERPRETACAO)

    def test_gerador_aprova_na_primeira_tentativa(self):
        modelo = Mock()
        modelo.generate.return_value = SimpleNamespace(
            content=json.dumps({"consulta_sql": COM_LITERAL, "parametros": [2025]}),
            load_seconds=0, prompt_eval_seconds=0, generation_seconds=0,
            prompt_tokens=0, generated_tokens=0)
        saida = SQLGenerator(modelo).generate(INTERPRETACAO, ESTRUTURA)
        self.assertEqual(saida["parametros"], ["Jataí", 2025])
        self.assertEqual(saida["tentativas_sql"], 1)
        self.assertNotIn("Jataí", saida["consulta_sql"])


class TesteAgregacaoDeclarada(unittest.TestCase):
    def resolver(self, campos_pedidos, campos_modelo):
        pedido = compactar_requisicao_validada(validar_requisicao({
            "entidade": "medições", "campos": campos_pedidos,
            "filtros": {"municipio": "Jataí", "ano": 2025}, "agrupamento": [],
            "agregacoes": [{"funcao": "MAX", "campo": "medicoes.vazao_m3_s"}],
        }))
        candidato = dict(INTERPRETACAO, campos_solicitados=campos_modelo)
        return resolver_mapeamento(candidato, pedido, ESTRUTURA)

    def test_aplica_funcao_declarada_ao_campo_sem_funcao(self):
        saida = self.resolver(["maior vazão"], ["medicoes.vazao_m3_s"])
        self.assertEqual(saida["campos_solicitados"], ["MAX(medicoes.vazao_m3_s)"])

    def test_mantem_funcao_ja_informada(self):
        saida = self.resolver(["maior vazão"], ["MAX(medicoes.vazao_m3_s)"])
        self.assertEqual(saida["campos_solicitados"], ["MAX(medicoes.vazao_m3_s)"])

    def test_nao_escolhe_entre_duas_projecoes_da_mesma_coluna(self):
        saida = self.resolver(["vazão", "maior vazão"],
                              ["medicoes.vazao_m3_s", "medicoes.vazao_m3_s"])
        self.assertNotIn("MAX(medicoes.vazao_m3_s)", saida["campos_solicitados"])


if __name__ == "__main__":
    unittest.main()
