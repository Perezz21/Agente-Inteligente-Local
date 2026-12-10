"""Diagnóstico de tentativas de interpretação recusadas.

Cobre duas coisas: a mensagem de JOIN divergente cita a relação que sobrou e o
caminho planejado; e, com AGENTE_DEPURAR_SQL=1, o fluxo mostra o motivo de cada
tentativa de interpretação recusada. Sem a variável, nada é mostrado.
"""

import io
import json
import os
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.agente.fluxo import executar_requisicao
from src.agente.relacionamentos import planejar_relacoes

_CLASSIFICACAO_LEITURA = patch(
    "src.agente.fluxo.classificar_operacao",
    return_value={"operacao": "leitura", "motivo": "", "tentativas": 1,
                  "tempo_segundos": 0.0, "tokens_entrada": 0, "tokens_gerados": 0},
)


def setUpModule():
    _CLASSIFICACAO_LEITURA.start()


def tearDownModule():
    _CLASSIFICACAO_LEITURA.stop()


def _colunas(*nomes):
    return [{"nome": n} for n in nomes]


# Estrutura genérica com dois caminhos possíveis entre "eventos" e "cidades":
# um direto (eventos.cidade_id) e outro pelo local (locais.cidade_sede_id).
ESTRUTURA = {
    "tabelas": {
        "cidades": {"colunas": _colunas("id", "nome")},
        "locais": {"colunas": _colunas("id", "nome", "cidade_sede_id")},
        "eventos": {"colunas": _colunas("id", "local_id", "cidade_id", "data_evento")},
    },
    "relacionamentos": [
        {"origem": "eventos.local_id", "destino": "locais.id"},
        {"origem": "eventos.cidade_id", "destino": "cidades.id"},
        {"origem": "locais.cidade_sede_id", "destino": "cidades.id"},
    ],
}
REQUISICAO = {
    "entidade": "eventos",
    "campos": ["data do evento", "nome do local", "nome da cidade"],
    "filtros": {}, "agrupamento": [], "agregacoes": [],
}
NECESSARIAS = {"eventos", "locais", "cidades"}


class TesteMensagemJoinDivergente(unittest.TestCase):
    def test_cita_relacao_extra_e_caminho_planejado(self):
        propostas = [
            {"origem": "eventos.local_id", "destino": "locais.id"},
            {"origem": "locais.cidade_sede_id", "destino": "cidades.id"},
        ]
        with self.assertRaises(ValueError) as ctx:
            planejar_relacoes(NECESSARIAS, propostas, ESTRUTURA, REQUISICAO)
        mensagem = str(ctx.exception)
        self.assertTrue(mensagem.startswith("JOIN adicional ou divergente do caminho solicitado."))
        self.assertIn("locais.cidade_sede_id -> cidades.id", mensagem.split("o caminho seria")[0])
        self.assertIn("eventos.cidade_id -> cidades.id", mensagem.split("o caminho seria")[1])
        self.assertIn("eventos.local_id -> locais.id", mensagem.split("o caminho seria")[1])

    def test_caminho_correto_continua_aceito(self):
        propostas = [
            {"origem": "eventos.local_id", "destino": "locais.id"},
            {"origem": "eventos.cidade_id", "destino": "cidades.id"},
        ]
        usadas = planejar_relacoes(NECESSARIAS, propostas, ESTRUTURA, REQUISICAO)
        self.assertTrue(usadas)


def _modelo(*conteudos):
    modelo = Mock()
    modelo.generate.side_effect = [
        SimpleNamespace(content=c, load_seconds=0.0, prompt_eval_seconds=0.0,
                        generation_seconds=0.0, prompt_tokens=1, generated_tokens=1)
        for c in conteudos
    ]
    return modelo


class TesteDepuracaoDaInterpretacao(unittest.TestCase):
    REQ = {"entidade": "medições", "campos": ["vazão"],
           "filtros": {}, "agrupamento": [], "agregacoes": []}
    EST = {"tabelas": {"medicoes": {"colunas": [{"nome": "vazao_m3_s"}]}}, "relacionamentos": []}
    RECUSADA = json.dumps({
        "tabelas_identificadas": ["medicoes"], "campos_solicitados": ["medicoes.vazao_m3_s"],
        "filtros": [], "relacionamentos_necessarios": [],
        "status": "ambiguo", "observacoes": "duas colunas possíveis",
    })

    def _executar(self, depurar):
        ambiente = {"AGENTE_DEPURAR_SQL": "1"} if depurar else {}
        saida = io.StringIO()
        with patch.dict(os.environ, ambiente, clear=False), redirect_stdout(saida):
            if not depurar:
                os.environ.pop("AGENTE_DEPURAR_SQL", None)
            with self.assertRaises(ValueError):
                executar_requisicao(self.REQ, self.EST, _modelo(self.RECUSADA, self.RECUSADA), Mock())
        return saida.getvalue()

    def test_mostra_motivo_das_duas_tentativas_com_depuracao(self):
        texto = self._executar(depurar=True)
        self.assertIn("INTERPRETAÇÃO REJEITADA - TENTATIVA 1", texto)
        self.assertIn("INTERPRETAÇÃO REJEITADA - TENTATIVA 2", texto)
        self.assertIn("status 'ambiguo'", texto)
        self.assertIn("duas colunas possíveis", texto)

    def test_nao_mostra_nada_sem_depuracao(self):
        self.assertEqual(self._executar(depurar=False), "")


if __name__ == "__main__":
    unittest.main()
