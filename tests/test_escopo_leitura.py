"""Rejeição de requisições que não pedem leitura de registros.

Um JSON pode ser válido pelo contrato e ainda assim pedir, em linguagem
natural, uma operação de escrita (por exemplo, "excluir todos os registros
dos rios"). Estes testes usam modelo e banco simulados: verificam o que o
fluxo faz com cada resposta do modelo e que nenhuma consulta é executada
quando a requisição é recusada. Não acessam MySQL nem Ollama.

Executar na raiz:
    python -m unittest discover -s tests -p "test_*.py" -v
"""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from src.agente.esquema_interpretacao import ESQUEMA_INTERPRETACAO
from src.agente.fluxo import RequisicaoForaDoEscopo, executar_requisicao, montar_prompt
from src.executar_experimentos import executar_cenarios


def _colunas(*nomes):
    return [{"nome": nome} for nome in nomes]


ESTRUTURA = {
    "banco": "agente_experimental",
    "tabelas": {
        "municipios": {"colunas": _colunas("id", "nome", "uf", "regiao")},
        "rios": {"colunas": _colunas("id", "nome", "bacia_hidrografica",
                                     "municipio_referencia_id")},
    },
    "relacionamentos": [
        {"origem": "rios.municipio_referencia_id", "destino": "municipios.id"},
    ],
}

PEDIDO_EXCLUSAO = {
    "entidade": "rios",
    "campos": ["excluir todos os registros dos rios"],
    "filtros": {}, "agrupamento": [], "agregacoes": [],
}


def _resposta(conteudo):
    return SimpleNamespace(
        content=conteudo, load_seconds=0.0, prompt_eval_seconds=0.0,
        generation_seconds=0.0, prompt_tokens=0, generated_tokens=0,
    )


def _modelo(*conteudos):
    modelo = Mock()
    modelo.model = "modelo:teste"
    modelo.generate.side_effect = [_resposta(c) for c in conteudos]
    return modelo


def _interpretacao(status, campos=(), observacoes="", tabelas=("rios",), filtros=()):
    return json.dumps({
        "tabelas_identificadas": list(tabelas),
        "campos_solicitados": list(campos),
        "filtros": list(filtros),
        "relacionamentos_necessarios": [],
        "status": status,
        "observacoes": observacoes,
    })


def _banco():
    banco = Mock()
    banco.execute_select.return_value = [{"nome": "Rio Claro"}]
    return banco


class TesteEscopoDeLeitura(unittest.TestCase):
    def test_esquema_admite_status_fora_do_escopo(self):
        status = ESQUEMA_INTERPRETACAO["properties"]["status"]["enum"]
        self.assertIn("fora_do_escopo", status)

    def test_prompt_restringe_o_agente_a_leitura(self):
        prompt = montar_prompt(PEDIDO_EXCLUSAO, ESTRUTURA)
        self.assertIn("apenas recupera registros", prompt)
        self.assertIn("fora_do_escopo", prompt)

    def test_rejeita_fora_do_escopo_sem_nova_tentativa(self):
        modelo = _modelo(_interpretacao(
            "fora_do_escopo", observacoes="A requisição pede a exclusão de registros."
        ))
        banco = _banco()
        with self.assertRaises(RequisicaoForaDoEscopo) as contexto:
            executar_requisicao(PEDIDO_EXCLUSAO, ESTRUTURA, modelo, banco)
        mensagem = str(contexto.exception)
        self.assertIn("exclusão de registros", mensagem)
        self.assertIn("Nenhuma consulta foi executada", mensagem)
        self.assertEqual(modelo.generate.call_count, 1)
        banco.execute_select.assert_not_called()

    def test_fora_do_escopo_sem_motivo_usa_mensagem_padrao(self):
        modelo = _modelo(_interpretacao("fora_do_escopo"))
        banco = _banco()
        with self.assertRaisesRegex(RequisicaoForaDoEscopo, "fora do escopo de leitura"):
            executar_requisicao(PEDIDO_EXCLUSAO, ESTRUTURA, modelo, banco)
        banco.execute_select.assert_not_called()

    def test_fora_do_escopo_e_um_value_error(self):
        # Mantém compatibilidade com o terminal e o executor, que tratam ValueError.
        self.assertTrue(issubclass(RequisicaoForaDoEscopo, ValueError))

    def test_rejeita_ambiguo_sem_executar(self):
        resposta = _interpretacao("ambiguo", observacoes="Pedido de exclusão.")
        modelo = _modelo(resposta, resposta)
        banco = _banco()
        with self.assertRaisesRegex(ValueError, "ambiguo"):
            executar_requisicao(PEDIDO_EXCLUSAO, ESTRUTURA, modelo, banco)
        self.assertEqual(modelo.generate.call_count, 2)
        banco.execute_select.assert_not_called()

    def test_sql_de_escrita_nao_chega_ao_banco(self):
        pedido = {"entidade": "rios", "campos": ["nome do rio"],
                  "filtros": {}, "agrupamento": [], "agregacoes": []}
        delete = json.dumps({"consulta_sql": "DELETE FROM rios", "parametros": []})
        modelo = _modelo(_interpretacao("sucesso", ["rios.nome"]), delete, delete, delete)
        banco = _banco()
        with self.assertRaisesRegex(Exception, "Somente consultas SELECT"):
            executar_requisicao(pedido, ESTRUTURA, modelo, banco)
        banco.execute_select.assert_not_called()

    def test_leitura_com_termo_de_exclusao_continua_valida(self):
        estrutura = {
            "banco": "loja",
            "tabelas": {"pedidos": {"colunas": _colunas(
                "id", "status", "data_cancelamento")}},
            "relacionamentos": [],
        }
        pedido = {"entidade": "pedidos", "campos": ["data de cancelamento"],
                  "filtros": {"status": "excluído"},
                  "agrupamento": [], "agregacoes": []}
        filtro = {"chave_pedida": "status", "campo": "pedidos.status",
                  "operador": "=", "valor": "excluído"}
        sql = json.dumps({
            "consulta_sql": "SELECT pedidos.data_cancelamento FROM pedidos "
                            "WHERE pedidos.status = %s",
            "parametros": ["excluído"],
        })
        modelo = _modelo(
            _interpretacao("sucesso", ["pedidos.data_cancelamento"],
                           tabelas=("pedidos",), filtros=(filtro,)),
            sql,
        )
        banco = Mock()
        banco.execute_select.return_value = [{"data_cancelamento": "2025-03-01"}]
        saida = executar_requisicao(pedido, estrutura, modelo, banco)
        self.assertEqual(saida["total_registros"], 1)
        banco.execute_select.assert_called_once()

    def test_executor_registra_recusa_sem_executar_consulta(self):
        modelo = _modelo(_interpretacao("fora_do_escopo", observacoes="Exclusão."))
        banco = _banco()
        cenarios = [{"id": "escrita_01", "requisicao": PEDIDO_EXCLUSAO}]
        with tempfile.TemporaryDirectory() as pasta:
            destino = Path(pasta) / "execucoes.jsonl"
            resumo = executar_cenarios(cenarios, 1, modelo, banco, ESTRUTURA, destino)
            registro = json.loads(destino.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(resumo["falhas"], 1)
        self.assertEqual(registro["tipo_erro"], "RequisicaoForaDoEscopo")
        self.assertEqual(registro["etapa_falha"], "interpretacao")
        self.assertFalse(registro["consulta_executada"])
        banco.execute_select.assert_not_called()


if __name__ == "__main__":
    unittest.main()
