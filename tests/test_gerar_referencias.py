"""Testes do gerador de gabaritos, sem acesso real ao MySQL."""

import unittest
from datetime import date
from decimal import Decimal
from unittest.mock import Mock

from src.gerar_referencias import preencher_cenarios, validar_referencia, valor_para_json


def cenario(**extra):
    base = {
        "id": "c1",
        "requisicao": {"entidade": "rios", "campos": ["nome"], "filtros": {},
                       "agrupamento": [], "agregacoes": []},
        "referencia": {
            "consulta": "SELECT rios.nome AS nome FROM rios WHERE rios.nome = %s",
            "parametros": ["Rio Claro"],
            "colunas": {"rios.nome": "nome"},
        },
    }
    base.update(extra)
    return base


class TesteGerarReferencias(unittest.TestCase):
    def test_converte_tipos_do_conector(self):
        self.assertEqual(valor_para_json(Decimal("21.10")), "21.10")
        self.assertEqual(valor_para_json(date(2025, 1, 15)), "2025-01-15")
        self.assertEqual(valor_para_json(3), 3)
        self.assertIsNone(valor_para_json(None))
        with self.assertRaises(ValueError):
            valor_para_json(b"binario")

    def test_preenche_gabarito_e_colunas(self):
        banco = Mock()
        banco.execute_select.return_value = [{"nome": "Rio Claro"}]
        dados = [cenario()]
        resumo = preencher_cenarios(dados, banco)
        banco.execute_select.assert_called_once_with(
            "SELECT rios.nome AS nome FROM rios WHERE rios.nome = %s", ["Rio Claro"]
        )
        self.assertEqual(resumo["preenchidos"], 1)
        self.assertEqual(dados[0]["resultado_esperado"], [{"nome": "Rio Claro"}])
        self.assertEqual(dados[0]["colunas_referencia"], {"rios.nome": "nome"})

    def test_nao_sobrescreve_gabarito_existente(self):
        banco = Mock()
        dados = [cenario(resultado_esperado=[{"nome": "Antigo"}])]
        resumo = preencher_cenarios(dados, banco)
        banco.execute_select.assert_not_called()
        self.assertEqual(resumo["mantidos"], 1)
        self.assertEqual(dados[0]["resultado_esperado"], [{"nome": "Antigo"}])

    def test_avisa_resultado_vazio(self):
        banco = Mock()
        banco.execute_select.return_value = []
        resumo = preencher_cenarios([cenario()], banco)
        self.assertEqual(resumo["vazios"], ["c1"])

    def test_rejeita_colunas_diferentes_da_referencia(self):
        banco = Mock()
        banco.execute_select.return_value = [{"outra": "x"}]
        with self.assertRaisesRegex(ValueError, "colunas retornadas"):
            preencher_cenarios([cenario()], banco)

    def test_rejeita_parametros_incoerentes(self):
        dados = cenario()
        dados["referencia"]["parametros"] = []
        with self.assertRaisesRegex(ValueError, "marcadores"):
            validar_referencia(dados)


if __name__ == "__main__":
    unittest.main()
