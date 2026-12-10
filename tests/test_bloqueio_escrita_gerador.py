"""Testes negativos do validador de SQL do gerador (primeira camada).

Confirmam que instruções de escrita e consultas fora do catálogo local são
rejeitadas antes de chegar ao DatabaseClient. Não acessam MySQL nem Ollama.

Executar na raiz:
    python -m unittest discover -s tests -p "test_*.py" -v
"""

import unittest

from src.agente.sql_generator import SQLGenerationError, SQLGenerator


ESTRUTURA = {
    "banco": "agente_experimental",
    "tabelas": {
        "rios": {"colunas": [{"nome": "id"}, {"nome": "nome"}]},
        "medicoes": {
            "colunas": [{"nome": "id"}, {"nome": "rio_id"}, {"nome": "vazao_m3_s"}]
        },
    },
    "relacionamentos": [{"origem": "medicoes.rio_id", "destino": "rios.id"}],
}

INTERPRETACAO = {
    "tabelas_identificadas": ["rios"],
    "campos_solicitados": ["rios.nome"],
    "filtros": [],
    "relacionamentos_necessarios": [],
}


class TesteBloqueioEscritaNoGerador(unittest.TestCase):
    def validar(self, sql, parametros=None):
        SQLGenerator._validate_query(
            sql, parametros or [], ESTRUTURA, INTERPRETACAO
        )

    def test_aceita_select_simples(self):
        self.validar("SELECT rios.nome FROM rios")

    def test_rejeita_instrucoes_de_escrita(self):
        casos = {
            "INSERT INTO rios (nome) VALUES (%s)": ["Novo rio"],
            "UPDATE rios SET nome = %s": ["Outro"],
            "DELETE FROM rios": [],
            "DROP TABLE rios": [],
            "TRUNCATE TABLE rios": [],
            "ALTER TABLE rios ADD COLUMN extra INT": [],
            "CREATE TABLE copia AS SELECT rios.nome FROM rios": [],
        }
        for sql, parametros in casos.items():
            with self.subTest(sql=sql):
                with self.assertRaises(SQLGenerationError):
                    self.validar(sql, parametros)

    def test_rejeita_escrita_apos_select(self):
        with self.assertRaises(SQLGenerationError):
            self.validar("SELECT rios.nome FROM rios; DELETE FROM rios")

    def test_rejeita_select_com_bloqueio_ou_into(self):
        for sql in (
            "SELECT rios.nome FROM rios FOR UPDATE",
            "SELECT rios.nome FROM rios LOCK IN SHARE MODE",
            "SELECT rios.nome INTO @copia FROM rios",
            "SELECT rios.nome FROM rios INTO OUTFILE '/tmp/rios.txt'",
        ):
            with self.subTest(sql=sql):
                with self.assertRaises(SQLGenerationError):
                    self.validar(sql)

    def test_rejeita_tabela_de_outro_banco(self):
        for sql in (
            "SELECT rios.nome FROM sakila.rios",
            "SELECT user.user FROM mysql.user",
        ):
            with self.subTest(sql=sql):
                with self.assertRaises(SQLGenerationError):
                    self.validar(sql)


if __name__ == "__main__":
    unittest.main()
