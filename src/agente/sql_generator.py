"""Geração e validação inicial de consultas SQL."""

import json
import os
import re
from collections import Counter
from typing import Any

import sqlglot
from sqlglot import exp

from src.agente.ollama_client import OllamaModelClient, OllamaModelError
from src.agente.projecao_sql import coluna_e_funcao, nome_de_saida
from src.agente.relacionamentos import chaves_do_catalogo, par_colunas
from src.agente.esquema_geracao_sql import ESQUEMA_GERACAO_SQL


def _estrutura_relevante(interpretacao: dict, estrutura: dict) -> dict:
    """Reduz somente o contexto do modelo, nunca o esquema do validador.

    Seleciona tabelas referenciadas pela interpretação e pelas FKs
    necessárias, independentemente dos nomes do banco.
    """
    tabelas = estrutura.get("tabelas", {})
    if not isinstance(tabelas, dict) or not tabelas:
        return estrutura

    nomes = {nome.casefold(): nome for nome in tabelas}
    usadas = set()

    def incluir_referencias(valor):
        if isinstance(valor, str):
            for nome, _ in re.findall(
                r"(?<![A-Za-z_0-9])([A-Za-z_][A-Za-z_0-9]*)\.([A-Za-z_][A-Za-z_0-9]*)",
                valor,
            ):
                real = nomes.get(nome.casefold())
                if real:
                    usadas.add(real)
        elif isinstance(valor, dict):
            for parte in valor.values():
                incluir_referencias(parte)
        elif isinstance(valor, list):
            for parte in valor:
                incluir_referencias(parte)

    for nome in interpretacao.get("tabelas_identificadas", []):
        if isinstance(nome, str) and nome.casefold() in nomes:
            usadas.add(nomes[nome.casefold()])

    for chave in (
        "campos_solicitados", "filtros", "relacionamentos_necessarios",
        "agrupamento", "agregacoes",
    ):
        incluir_referencias(interpretacao.get(chave, []))

    if not usadas or len(usadas) == len(tabelas):
        return estrutura

    relacionamentos = []
    for relacao in estrutura.get("relacionamentos", []):
        origem = relacao.get("origem", "").split(".", 1)[0]
        destino = relacao.get("destino", "").split(".", 1)[0]
        if origem in usadas and destino in usadas:
            relacionamentos.append(relacao)

    return {
        "banco": estrutura.get("banco"),
        "tabelas": {nome: dados for nome, dados in tabelas.items() if nome in usadas},
        "relacionamentos": relacionamentos,
    }



def _remover_where_true_redundante(
    consulta: str, parametros: list, interpretacao: dict
) -> str:
    """Normaliza exclusivamente WHERE TRUE final, sem filtros solicitados.

    Não modifica outras expressões WHERE nem consultas parametrizadas.
    A consulta resultante ainda passa integralmente pelo validador SQL.
    """
    if parametros or interpretacao.get("filtros"):
        return consulta
    return re.sub(
        r"\s+WHERE\s+TRUE\s*;?\s*$",
        "",
        consulta,
        flags=re.IGNORECASE,
    )


_COMPARACOES = {exp.EQ: "=", exp.NEQ: "!=", exp.GT: ">", exp.GTE: ">=",
                exp.LT: "<", exp.LTE: "<="}


def _coluna_e_operador(condicao: exp.Expression) -> tuple[exp.Column, str] | None:
    """Coluna e operador de uma comparação simples, incluindo YEAR(coluna) = valor."""
    operador = next((simbolo for classe, simbolo in _COMPARACOES.items()
                     if isinstance(condicao, classe)), None)
    if operador is None:
        return None
    esquerda = condicao.this
    if (isinstance(esquerda, exp.Func) and esquerda.sql_name().upper() == "YEAR"
            and operador == "="):
        coluna = esquerda.this
        if isinstance(coluna, exp.TsOrDsToDate):
            coluna = coluna.this
        operador = "ANO_IGUAL"
    else:
        coluna = esquerda
    if not isinstance(coluna, exp.Column) or not coluna.table:
        return None
    return coluna, operador


def _coluna_com_valor_literal(condicao: exp.Expression, aliases: dict) -> str | None:
    """Nome tabela.coluna de um filtro cujo valor foi escrito na própria consulta."""
    if not isinstance(condicao.args.get("expression"), exp.Literal):
        return None
    encontrado = _coluna_e_operador(condicao)
    if encontrado is None:
        return None
    coluna = encontrado[0]
    tabela = aliases.get(coluna.table.casefold(), coluna.table)
    return f"{tabela}.{coluna.name}"


def _valor_do_literal(literal: exp.Literal) -> Any:
    if literal.is_string:
        return literal.this
    try:
        return int(literal.this)
    except ValueError:
        return float(literal.this)


def _parametrizar_valores_de_filtros(
    consulta: str, parametros: list, interpretacao: dict
) -> tuple[str, list]:
    """Troca por %s um valor escrito na consulta que repete um filtro aprovado.

    Só age quando coluna, operador, tipo e valor coincidem exatamente com um
    filtro da interpretação, e o WHERE é uma conjunção de comparações simples.
    Em qualquer outra situação devolve a consulta sem alteração. O resultado
    passa integralmente pelo validador SQL.
    """
    filtros = interpretacao.get("filtros") or []
    if not filtros or "?" in consulta:
        return consulta, parametros
    try:
        arvore = sqlglot.parse_one(consulta.strip().rstrip(";").replace("%s", "?"), read="mysql")
    except Exception:
        return consulta, parametros
    where = arvore.args.get("where") if isinstance(arvore, exp.Select) else None
    if where is None:
        return consulta, parametros
    marcadores = list(arvore.find_all(exp.Placeholder))
    if any(not m.find_ancestor(exp.Where) for m in marcadores) or len(marcadores) != len(parametros):
        return consulta, parametros

    condicoes, pendentes = [], [where.this]
    while pendentes:
        atual = pendentes.pop(0)
        if isinstance(atual, exp.And):
            pendentes[:0] = [atual.this, atual.expression]
        else:
            condicoes.append(atual)

    esperados = [(f["campo"].casefold(), f["operador"], f["valor"]) for f in filtros
                 if isinstance(f, dict) and isinstance(f.get("campo"), str)]
    restantes = list(parametros)
    novos, alterou = [], False
    for condicao in condicoes:
        direita = condicao.args.get("expression")
        if isinstance(direita, exp.Placeholder):
            if not restantes:
                return consulta, parametros
            novos.append(restantes.pop(0))
            continue
        encontrado = _coluna_e_operador(condicao)
        if not isinstance(direita, exp.Literal) or encontrado is None:
            return consulta, parametros
        coluna, operador = encontrado
        valor = _valor_do_literal(direita)
        chave = (f"{coluna.table}.{coluna.name}".casefold(), operador)
        correspondente = next((e for e in esperados if (e[0], e[1]) == chave
                               and type(e[2]) is type(valor) and e[2] == valor), None)
        if correspondente is None:
            return consulta, parametros
        esperados.remove(correspondente)
        direita.replace(exp.Placeholder())
        novos.append(valor)
        alterou = True
    if not alterou or restantes:
        return consulta, parametros
    return arvore.sql(dialect="mysql").replace("?", "%s"), novos


def _contagem_na_coluna_declarada(consulta: str, interpretacao: dict) -> str:
    """Troca COUNT(*) pela contagem que a interpretação declarou.

    Só age quando a interpretação tem exatamente uma contagem, como
    COUNT(pedido.id), e a projeção tem exatamente um COUNT(*). Fora disso
    devolve a consulta sem alteração; o resultado passa pelo validador.
    """
    declaradas = [c for c in interpretacao.get("campos_solicitados") or []
                  if isinstance(c, str) and re.fullmatch(r"\s*COUNT\(\s*\w+\.\w+\s*\)\s*", c, re.I)]
    if len(declaradas) != 1 or "*" not in consulta:
        return consulta
    tabela, coluna = re.search(r"\(\s*(\w+)\.(\w+)", declaradas[0]).groups()
    try:
        arvore = sqlglot.parse_one(consulta.strip().rstrip(";").replace("%s", "?"), read="mysql")
    except Exception:
        return consulta
    if not isinstance(arvore, exp.Select):
        return consulta
    estrelas = [c for e in arvore.expressions for c in e.find_all(exp.Count)
                if isinstance(c.this, exp.Star)]
    if len(estrelas) != 1:
        return consulta
    estrelas[0].this.replace(exp.column(coluna, table=tabela))
    return arvore.sql(dialect="mysql").replace("?", "%s")


class SQLGenerationError(RuntimeError):
    """Falha com indicadores da última tentativa, sem dados nos indicadores."""

    def __init__(self, mensagem, *, etapa="geracao_sql", sintaxe=None, tentativas_sql=None):
        super().__init__(mensagem)
        self.etapa = etapa
        self.sintaxe = sintaxe
        self.tentativas_sql = tentativas_sql


class SQLGenerator:
    """Gera consultas SQL com auxílio do modelo local."""

    def __init__(self, modelo: OllamaModelClient) -> None:
        self.modelo = modelo

    def generate(
        self,
        interpretacao: dict[str, Any],
        estrutura: dict[str, Any],
    ) -> dict[str, Any]:
        """Gera, valida e tenta corrigir automaticamente a consulta SQL."""

        max_tentativas = 3
        estrutura_prompt = _estrutura_relevante(interpretacao, estrutura)

        prompt_inicial = self._build_initial_prompt(
            interpretacao,
            estrutura_prompt,
        )

        ultimo_erro = ""
        prompt = prompt_inicial

        for tentativa in range(1, max_tentativas + 1):

            try:
                resultado = self.modelo.generate(
                    prompt=prompt, max_tokens=700, json_schema=ESQUEMA_GERACAO_SQL
                )
            except OllamaModelError as erro:
                raise SQLGenerationError("Falha ao gerar SQL no modelo local.",
                                         tentativas_sql=tentativa) from erro
            etapa, sintaxe = "geracao_sql", None

            if os.getenv("AGENTE_DEPURAR_SQL") == "1":
                print(f"\nRESPOSTA BRUTA DO MODELO - TENTATIVA {tentativa}")
                print(resultado.content)

            try:
                resposta = self._parse_model_response(
                    resultado.content
                )

                consulta = resposta.get("consulta_sql")
                parametros = resposta.get("parametros")

                if not isinstance(consulta, str) or not consulta.strip():
                    raise SQLGenerationError(
                        "A resposta não contém uma consulta SQL válida."
                    )

                if not isinstance(parametros, list):
                    raise SQLGenerationError(
                        "Os parâmetros da consulta devem ser uma lista."
                    )

                consulta = _remover_where_true_redundante(
                    consulta, parametros, interpretacao
                )
                consulta, parametros = _parametrizar_valores_de_filtros(
                    consulta, parametros, interpretacao
                )
                consulta = _contagem_na_coluna_declarada(consulta, interpretacao)

                etapa = "validacao_sql"
                self._validate_query(
                    consulta,
                    parametros,
                    estrutura,
                    interpretacao,
                )

                print(
                    f"\nConsulta aprovada na tentativa {tentativa}."
                )

                return {
                    "consulta_sql": consulta.strip().rstrip(";"),
                    "parametros": parametros,
                    "tentativas_sql": tentativa,
                }

            except json.JSONDecodeError:
                ultimo_erro = (
                    "O modelo não retornou um JSON válido "
                    "para a consulta SQL."
                )

            except SQLGenerationError as erro:
                sintaxe = erro.sintaxe
                ultimo_erro = str(erro)

            if tentativa == max_tentativas:
                break

            print(
                f"\nConsulta rejeitada na tentativa {tentativa}: "
                f"{ultimo_erro}"
            )
            print("Solicitando correção ao modelo local...")

            # Não realimentar explicações longas ou malformadas ao modelo.
            resposta_anterior = (
                resultado.content if ultimo_erro !=
                "O modelo não retornou um JSON válido para a consulta SQL."
                else ""
            )

            prompt = (
                f"{prompt_inicial}\nCorrija a consulta rejeitada.\n"
                f"ERRO ENCONTRADO:\n{ultimo_erro}\n"
                f"RESPOSTA ANTERIOR:\n{resposta_anterior}"
            )

        raise SQLGenerationError(
            f"A consulta não foi aprovada após {max_tentativas} "
            f"tentativas. Último erro: {ultimo_erro}",
            etapa=etapa, sintaxe=sintaxe, tentativas_sql=max_tentativas,
        )

    @staticmethod
    def _parse_model_response(conteudo: str) -> dict[str, Any]:
        """Interpreta o JSON retornado pelo modelo."""

        if not isinstance(conteudo, str):
            raise SQLGenerationError("Conteúdo do modelo em formato inesperado.")
        conteudo = conteudo.strip()

        # Remove cercas Markdown, se o modelo as utilizar.
        if conteudo.startswith("```"):
            linhas = conteudo.splitlines()

            linhas = linhas[1:]

            if linhas and linhas[-1].strip() == "```":
                linhas = linhas[:-1]

            conteudo = "\n".join(linhas).strip()

        resposta = json.loads(conteudo)

        if not isinstance(resposta, dict):
            raise SQLGenerationError(
                "A resposta do modelo não é um objeto JSON."
            )

        if set(resposta) != {"consulta_sql", "parametros"}:
            raise SQLGenerationError("Campos inesperados ou ausentes na resposta SQL.")
        return resposta

    @staticmethod
    def _build_initial_prompt(
        interpretacao: dict[str, Any],
        estrutura: dict[str, Any],
    ) -> str:
        """Monta o prompt inicial para geração da consulta."""

        return f"""
Você é um componente especializado em gerar consultas SQL para MySQL.

Sua tarefa é transformar a interpretação estruturada em uma consulta SQL
válida, utilizando exclusivamente as tabelas, colunas e relacionamentos
disponíveis na estrutura do banco de dados.

REGRAS OBRIGATÓRIAS:

- Gere um único SELECT, sem comentários ou SELECT *.
- Selecione exatamente os campos pedidos, com suas colunas e funções de
  agregação originais. Não substitua os campos por identificadores.
- Qualifique as colunas com o nome completo da tabela, sem aliases de tabela.
  Use AS para distinguir colunas de saída com nomes repetidos.
- Use exatamente os relacionamentos necessários da interpretação nos JOINs,
  incluindo todos os componentes nas condições ON.
- Preserve todos os campos, operadores e valores dos filtros solicitados.
  Use um %s por filtro e forneça os valores em parametros na mesma ordem.
  Para ANO_IGUAL use YEAR(coluna) = %s. Sem filtros, omita WHERE e use [].
- Preserve o agrupamento solicitado. Ao combinar agregações e colunas
  não agregadas, agrupe pelas colunas não agregadas. Não acrescente grupos.

FORMATO OBRIGATÓRIO DA RESPOSTA:

Retorne exclusivamente um objeto JSON com as propriedades:
- consulta_sql: contendo a consulta SQL.
- parametros: contendo uma lista com os valores dos filtros.

Não inclua explicações, comentários ou blocos Markdown.

INTERPRETAÇÃO:
{json.dumps(interpretacao, ensure_ascii=False, indent=2)}

ESTRUTURA DO BANCO:
{json.dumps(estrutura, ensure_ascii=False, indent=2)}
"""

    @staticmethod
    def _validate_query(
        consulta: str,
        parametros: list[Any],
        estrutura: dict[str, Any],
        interpretacao: dict[str, Any],

    ) -> None:
        """Valida a sintaxe, as tabelas, as colunas e as agregações."""

        consulta = consulta.strip()

        # Remove um eventual ponto e vírgula final.
        if consulta.endswith(";"):
            consulta = consulta[:-1].strip()

        # Não permite múltiplas instruções.
        if ";" in consulta:
            raise SQLGenerationError(
                "A consulta contém múltiplas instruções SQL."
            )

        # Não permite comentários SQL.
        if re.search(r"--|/\*|\*/|#", consulta):
            raise SQLGenerationError(
                "Comentários SQL não são permitidos."
            )

        # Confere os parâmetros.
        quantidade_parametros = consulta.count("%s")

        if quantidade_parametros != len(parametros):
            raise SQLGenerationError(
                "A quantidade de parâmetros não corresponde "
                "à quantidade de marcadores %s."
            )

        for valor in parametros:
            if not isinstance(
                valor,
                (str, int, float, bool, type(None)),
            ):
                raise SQLGenerationError(
                    "Foi encontrado um parâmetro com tipo não permitido."
                )

        # Substitui os marcadores para permitir a análise sintática.
        consulta_analise = consulta.replace("%s", "?")

        try:
            comandos = sqlglot.parse(
                consulta_analise,
                read="mysql",
            )
        except Exception as exc:
            raise SQLGenerationError(
                "Não foi possível analisar a sintaxe da consulta SQL.", sintaxe=False
            ) from exc

        if len(comandos) != 1 or comandos[0] is None:
            raise SQLGenerationError(
                "A consulta deve conter somente uma instrução SQL."
            )

        try:
            SQLGenerator._validar_select(comandos[0], parametros, estrutura, interpretacao)
        except SQLGenerationError as erro:
            erro.sintaxe = True
            erro.etapa = "validacao_sql"
            raise

    @staticmethod
    def _validar_select(arvore, parametros, estrutura, interpretacao) -> None:

        if not isinstance(arvore, exp.Select):
            raise SQLGenerationError(
                "Somente consultas SELECT são permitidas."
            )

        clausulas = {"expressions", "from_", "from", "joins", "where", "group", "order"}
        if any(valor and chave not in clausulas for chave, valor in arvore.args.items()):
            raise SQLGenerationError("Cláusula SELECT fora das operações solicitadas.")
        if any(isinstance(no, exp.Select) and no is not arvore for no in arvore.walk()):
            raise SQLGenerationError("Subconsultas não são suportadas.")
        ordem = arvore.args.get("order")
        if ordem and any(not isinstance(item.this, exp.Column) for item in ordem.expressions):
            raise SQLGenerationError("Ordenação deve utilizar colunas qualificadas.")

        # Recupera as tabelas disponíveis no banco.
        tabelas_disponiveis = estrutura["tabelas"]

        # Cria um índice sem distinção entre maiúsculas e minúsculas.
        esquema_tabelas = {
            nome.casefold(): nome
            for nome in tabelas_disponiveis
        }

        colunas_por_tabela = {
            nome: {
                coluna["nome"].casefold()
                for coluna in dados["colunas"]
            }
            for nome, dados in tabelas_disponiveis.items()
        }

        # Identifica as tabelas utilizadas e seus aliases.
        tabelas_utilizadas = set()
        aliases = {}
        referencias_sql = set()

        for tabela in arvore.find_all(exp.Table):

            if (tabela.catalog or (tabela.db and tabela.db != estrutura.get("banco"))
                    or not isinstance(tabela.this, exp.Identifier)):
                raise SQLGenerationError("A tabela deve pertencer ao catálogo local.")
            nome_informado = tabela.name
            nome_real = esquema_tabelas.get(
                nome_informado.casefold()
            )

            if nome_real is None:
                raise SQLGenerationError(
                    f"Tabela não existente no esquema: {nome_informado}."
                )

            referencia = tabela.alias_or_name.casefold()
            if nome_real in tabelas_utilizadas or referencia in aliases or (
                referencia in esquema_tabelas and esquema_tabelas[referencia] != nome_real
            ):
                raise SQLGenerationError("Repetição de tabela ou alias ambíguo no JOIN.")
            referencias_sql.add(referencia)
            tabelas_utilizadas.add(nome_real)
            aliases[referencia] = nome_real
            aliases[nome_real.casefold()] = nome_real

        if not tabelas_utilizadas:
            raise SQLGenerationError(
                "A consulta não identifica nenhuma tabela."
            )

        # Verifica se todas as colunas pertencem ao esquema.
        for coluna in arvore.find_all(exp.Column):

            if coluna.catalog or (coluna.db and coluna.db != estrutura.get("banco")):
                raise SQLGenerationError("Coluna fora do esquema local.")
            if coluna.name == "*":
                continue

            tabela_referenciada = coluna.table

            if not tabela_referenciada:
                raise SQLGenerationError(
                    f"Coluna sem identificação da tabela: {coluna.name}."
                )

            tabela_real = aliases.get(
                tabela_referenciada.casefold()
            )

            if tabela_referenciada.casefold() not in referencias_sql or tabela_real is None:
                raise SQLGenerationError(
                    f"Tabela não identificada para a coluna: "
                    f"{tabela_referenciada}. "
                    f"Referências reconhecidas: {sorted(aliases.keys())}."
                )

            if coluna.name.casefold() not in colunas_por_tabela[tabela_real]:
                raise SQLGenerationError(
                    f"Coluna não existente: {tabela_real}.{coluna.name}."
                )

        # Valida se a consulta retorna exatamente os campos solicitados.

        def extrair_assinatura(expressao: exp.Expression) -> tuple:
            """Identifica tabela, coluna e função de agregação."""

            assinatura = coluna_e_funcao(expressao)
            if assinatura is None:
                raise SQLGenerationError("Expressão ou função de agregação não suportada na projeção.")
            coluna, agregacao = assinatura

            tabela = coluna.table
            nome_coluna = coluna.name

            tabela_real = aliases.get(tabela.casefold())

            if tabela_real is None:
                raise SQLGenerationError(
                    f"Tabela não identificada na projeção: {tabela}."
                )

            return (
                tabela_real.casefold(),
                nome_coluna.casefold(),
                agregacao,
            )

        campos_esperados = Counter()

        for campo in interpretacao.get("campos_solicitados", []):

            try:
                expressao = sqlglot.parse_one(
                    f"SELECT {campo}",
                    read="mysql",
                ).expressions[0]

                assinatura = extrair_assinatura(expressao)

                campos_esperados[assinatura] += 1

            except SQLGenerationError:
                raise

            except Exception as exc:
                raise SQLGenerationError(
                    f"Campo solicitado inválido na interpretação: {campo}."
                ) from exc

        campos_encontrados = Counter(
            extrair_assinatura(projecao)
            for projecao in arvore.expressions
        )

        campos_faltantes = campos_esperados - campos_encontrados
        campos_extras = campos_encontrados - campos_esperados

        if campos_faltantes or campos_extras:

            detalhes = []

            if campos_faltantes:
                detalhes.append(
                    "Campos solicitados ausentes na consulta: "
                    f"{sorted(campos_faltantes.elements(), key=str)}"
                )

            if campos_extras:
                detalhes.append(
                    "Campos não solicitados encontrados na consulta: "
                    f"{sorted(campos_extras.elements(), key=str)}"
                )

            raise SQLGenerationError("; ".join(detalhes))

        nomes_saida = [nome_de_saida(projecao) for projecao in arvore.expressions]
        if len(nomes_saida) != len(set(nomes_saida)):
            raise SQLGenerationError("Colunas de saída com o mesmo nome. Use aliases AS distintos.")

        # Valida se os filtros da consulta correspondem à interpretação.

        def separar_condicoes(expressao: exp.Expression) -> list:
            """Separa condições ligadas por AND."""

            if isinstance(expressao, exp.And):
                return (
                    separar_condicoes(expressao.this)
                    + separar_condicoes(expressao.expression)
                )

            return [expressao]

        def extrair_filtro(condicao: exp.Expression) -> tuple:
            """Extrai campo, operador e valor de uma condição SQL."""

            operadores = {
                exp.EQ: "=",
                exp.NEQ: "!=",
                exp.GT: ">",
                exp.GTE: ">=",
                exp.LT: "<",
                exp.LTE: "<=",
            }

            operador = next(
                (
                    simbolo
                    for classe, simbolo in operadores.items()
                    if isinstance(condicao, classe)
                ),
                None,
            )

            if operador is None:
                raise SQLGenerationError(
                    "A consulta contém um operador de filtro "
                    "ainda não suportado pelo validador."
                )

            esquerda = condicao.this
            direita = condicao.expression

            # Identifica filtros por ano: YEAR(campo) = %s.

            ano_igual = (
                isinstance(esquerda, exp.Func)
                and esquerda.sql_name().upper() == "YEAR"
                and operador == "="
            )

            if ano_igual:
                coluna = esquerda.this
                if isinstance(coluna, exp.TsOrDsToDate):
                    coluna = coluna.this
                if not isinstance(coluna, exp.Column):
                    raise SQLGenerationError(
                        "Não foi possível identificar a coluna "
                        "utilizada no filtro por ano."
                    )

                operador = "ANO_IGUAL"

            elif isinstance(esquerda, exp.Column):
                coluna = esquerda

            else:
                raise SQLGenerationError(
                    "Não foi possível identificar o campo "
                    "utilizado em uma condição SQL."
                )

            tabela_real = aliases.get(coluna.table.casefold())

            if tabela_real is None:
                raise SQLGenerationError(
                    f"Tabela não identificada no filtro: {coluna.table}."
                )

            if not isinstance(direita, exp.Placeholder) or direita.this is not None:
                raise SQLGenerationError(
                    "Os valores dos filtros devem utilizar "
                    "parâmetros %s, não valores inseridos diretamente."
                )

            return (
                f"{tabela_real}.{coluna.name}".casefold(),
                operador,
            )

        filtros_esperados = [
            (
                filtro["campo"].casefold(),
                filtro["operador"].upper()
                if filtro["operador"] == "ANO_IGUAL"
                else filtro["operador"],
                type(filtro["valor"]).__name__, filtro["valor"],
            )
            for filtro in interpretacao.get("filtros", [])
        ]

        where = arvore.args.get("where")

        if where is None:
            filtros_encontrados = []
        else:
            condicoes = separar_condicoes(where.this)

            for condicao in condicoes:
                coluna_literal = _coluna_com_valor_literal(condicao, aliases)
                if coluna_literal is not None:
                    raise SQLGenerationError(
                        f"O filtro em {coluna_literal} tem o valor escrito "
                        "diretamente na consulta. Use %s no lugar do valor e "
                        "envie o valor na lista parametros, na mesma ordem."
                    )

            if len(condicoes) != len(parametros):
                raise SQLGenerationError(
                    "A quantidade de condições da consulta não "
                    "corresponde à quantidade de parâmetros informados."
                )

            filtros_encontrados = []

            for indice, condicao in enumerate(condicoes):
                campo, operador = extrair_filtro(condicao)

                filtros_encontrados.append(
                    (
                        campo,
                        operador,
                        type(parametros[indice]).__name__, parametros[indice],
                    )
                )

        filtros_pendentes = list(filtros_esperados)

        for filtro in filtros_encontrados:
            if filtro in filtros_pendentes:
                filtros_pendentes.remove(filtro)

        filtros_extras = list(filtros_encontrados)

        for filtro in filtros_esperados:
            if filtro in filtros_extras:
                filtros_extras.remove(filtro)

        if filtros_pendentes or filtros_extras:
            detalhes = []

            if filtros_pendentes:
                detalhes.append(
                    f"Filtros solicitados ausentes ou incorretos: "
                    f"{[f[:2] for f in filtros_pendentes]}"
                )

            if filtros_extras:
                detalhes.append(
                    f"Filtros não solicitados encontrados: "
                    f"{[f[:2] for f in filtros_extras]}"
                )

            raise SQLGenerationError("; ".join(detalhes))

        # Verifica a estrutura das agregações e do GROUP BY.
        projecoes = arvore.expressions

        colunas_nao_agregadas = set()
        possui_agregacao = False

        for projecao in projecoes:

            contem_agregacao = any(
                isinstance(no, exp.AggFunc)
                for no in projecao.walk()
            )

            if contem_agregacao:
                possui_agregacao = True

            else:
                for coluna in projecao.find_all(exp.Column):

                    tabela_real = aliases.get(
                        coluna.table.casefold()
                    )

                    colunas_nao_agregadas.add(
                        (tabela_real, coluna.name.casefold())
                    )

        if possui_agregacao and colunas_nao_agregadas:

            agrupamento = arvore.args.get("group")

            if agrupamento is None:
                raise SQLGenerationError(
                    "A consulta possui funções de agregação e colunas "
                    "não agregadas, mas não contém GROUP BY."
                )

            colunas_agrupadas = set()

            for expressao in agrupamento.expressions:

                for coluna in expressao.find_all(exp.Column):

                    tabela_real = aliases.get(
                        coluna.table.casefold()
                    )

                    colunas_agrupadas.add(
                        (tabela_real, coluna.name.casefold())
                    )

            colunas_faltantes = (
                colunas_nao_agregadas - colunas_agrupadas
            )

            if colunas_faltantes:
                raise SQLGenerationError(
                    "O GROUP BY não contempla todas as colunas "
                    "selecionadas fora das funções de agregação: "
                    f"{sorted(colunas_faltantes)}."
                )

        # Verifica se os JOINs correspondem aos relacionamentos esperados.
        def extrair_relacionamentos(lista: Any) -> set[frozenset]:
            if not isinstance(lista, list):
                raise SQLGenerationError(
                    "Os relacionamentos devem ser informados em uma lista."
                )

            relacionamentos = set()

            for item in lista:
                if not isinstance(item, dict):
                    raise SQLGenerationError(
                        "Relacionamento com estrutura inválida."
                    )

                origem = item.get("origem")
                destino = item.get("destino")

                if (
                    not isinstance(origem, str)
                    or not isinstance(destino, str)
                    or len(origem.split(".")) != 2
                    or len(destino.split(".")) != 2
                    or not all(origem.split("."))
                    or not all(destino.split("."))
                ):
                    raise SQLGenerationError(
                        "Relacionamento com colunas inválidas."
                    )

                relacionamentos.add(
                    par_colunas(origem, destino)
                )

            return relacionamentos

        esperados = extrair_relacionamentos(
            interpretacao.get("relacionamentos_necessarios", [])
        )
        permitidos = extrair_relacionamentos(
            estrutura.get("relacionamentos", [])
        )

        if not esperados.issubset(permitidos):
            raise SQLGenerationError(
                "A interpretação contém relacionamentos inexistentes no banco."
            )

        restricoes = chaves_do_catalogo(estrutura)
        encontrados = set()

        def analisar_on(condicao: exp.Expression, pares: set) -> None:
            if isinstance(condicao, exp.Paren):
                analisar_on(condicao.this, pares)
                return

            if isinstance(condicao, exp.And):
                analisar_on(condicao.this, pares)
                analisar_on(condicao.expression, pares)
                return

            if not isinstance(condicao, exp.EQ):
                raise SQLGenerationError(
                    "A condição ON contém uma expressão não suportada."
                )

            esquerda, direita = condicao.this, condicao.expression

            if not (
                isinstance(esquerda, exp.Column)
                and isinstance(direita, exp.Column)
            ):
                raise SQLGenerationError(
                    "JOIN deve comparar duas colunas qualificadas."
                )

            if not esquerda.table or not direita.table:
                raise SQLGenerationError(
                    "Coluna do JOIN sem identificação da tabela."
                )

            tabela_esquerda = aliases.get(esquerda.table.casefold())
            tabela_direita = aliases.get(direita.table.casefold())

            if not tabela_esquerda or not tabela_direita:
                raise SQLGenerationError(
                    "O JOIN usa uma tabela não reconhecida."
                )

            pares.add(
                par_colunas(
                    f"{tabela_esquerda}.{esquerda.name}",
                    f"{tabela_direita}.{direita.name}",
                )
            )

        origem_from = arvore.args.get("from_") or arvore.args.get("from")
        if not origem_from or not isinstance(origem_from.this, exp.Table):
            raise SQLGenerationError("FROM deve identificar uma tabela do esquema.")
        ligadas = {origem_from.this.name.casefold()}
        for join in arvore.find_all(exp.Join):
            condicao_on = join.args.get("on")

            if condicao_on is None:
                raise SQLGenerationError(
                    "JOIN sem condição ON não é permitido."
                )

            pares = set()
            analisar_on(condicao_on, pares)
            cobertos = set()
            for componentes in restricoes:
                if componentes <= pares:
                    cobertos.update(componentes)
            if (pares & permitidos) - cobertos:
                raise SQLGenerationError("JOIN com chave estrangeira composta incompleta.")
            nova = join.this.name.casefold()
            for par in pares:
                tabelas_par = {col.split(".")[0] for col in par}
                if nova not in tabelas_par or not ligadas.intersection(tabelas_par):
                    raise SQLGenerationError("O ON deve ligar a nova tabela a uma tabela anterior.")
            ligadas.add(nova)
            encontrados.update(pares)

        faltantes = esperados - encontrados
        extras = encontrados - esperados

        if faltantes or extras:
            raise SQLGenerationError(
                "Os relacionamentos JOIN divergem da interpretação. "
                f"Ausentes: {sorted(map(sorted, faltantes))}. "
                f"Adicionais: {sorted(map(sorted, extras))}."
            )

        planejadas = interpretacao.get("tabelas_identificadas")
        if planejadas and {t.casefold() for t in planejadas} != ligadas:
            raise SQLGenerationError("Tabelas consultadas divergem do plano de relacionamentos.")

        # Validação semântica completa do agrupamento.
        # Sem agrupamento explícito, as colunas não agregadas da
        # projeção definem o agrupamento esperado quando há agregação.
        def assinatura_coluna(expressao: exp.Expression) -> str:
            if not isinstance(expressao, exp.Column):
                raise SQLGenerationError(
                    "GROUP BY deve utilizar apenas colunas qualificadas."
                )

            if not expressao.table:
                raise SQLGenerationError(
                    "Coluna do GROUP BY sem identificação da tabela."
                )

            tabela = aliases.get(expressao.table.casefold())
            if tabela is None:
                raise SQLGenerationError(
                    "Tabela não identificada no GROUP BY."
                )

            return f"{tabela}.{expressao.name}".casefold()

        agrupamento_sql = arvore.args.get("group")
        colunas_agrupamento_sql = []

        if agrupamento_sql is not None:
            if any(v for k, v in agrupamento_sql.args.items() if k != "expressions"):
                raise SQLGenerationError("GROUP BY deve conter apenas as colunas solicitadas, sem subtotais.")
            colunas_agrupamento_sql = [
                assinatura_coluna(item)
                for item in agrupamento_sql.expressions
            ]

        if len(colunas_agrupamento_sql) != len(set(colunas_agrupamento_sql)):
            raise SQLGenerationError(
                "GROUP BY contém colunas repetidas."
            )

        agrupamento_interpretado = interpretacao.get("agrupamento")
        if agrupamento_interpretado is not None:
            if not isinstance(agrupamento_interpretado, list):
                raise SQLGenerationError(
                    "O agrupamento da interpretação deve ser uma lista."
                )
            colunas_esperadas_group = []
            for campo in agrupamento_interpretado:
                if not isinstance(campo, str):
                    raise SQLGenerationError(
                        "Agrupamento inválido na interpretação."
                    )
                try:
                    coluna = sqlglot.parse_one(
                        f"SELECT {campo}", read="mysql"
                    ).expressions[0]
                except Exception as exc:
                    raise SQLGenerationError(
                        "Agrupamento inválido na interpretação."
                    ) from exc
                colunas_esperadas_group.append(assinatura_coluna(coluna))
        elif possui_agregacao:
            colunas_esperadas_group = [
                f"{tabela}.{coluna}".casefold()
                for tabela, coluna in colunas_nao_agregadas
            ]
        else:
            colunas_esperadas_group = []

        # Uma agregação global válida não precisa de GROUP BY.
        # Uma consulta sem agregação também não deve agrupar implicitamente.
        if set(colunas_agrupamento_sql) != set(colunas_esperadas_group):
            raise SQLGenerationError(
                "GROUP BY diferente do agrupamento solicitado. "
                f"Esperado: {sorted(set(colunas_esperadas_group))}. "
                f"Encontrado: {sorted(set(colunas_agrupamento_sql))}."
            )

        # Confere os detalhes das agregações explicitadas no JSON original
        # quando foram preservados na interpretação.
        agregacoes_esperadas = interpretacao.get("agregacoes")
        if agregacoes_esperadas is not None:
            if not isinstance(agregacoes_esperadas, list):
                raise SQLGenerationError(
                    "A lista de agregações da interpretação é inválida."
                )

            assinaturas_esperadas = set()
            for item in agregacoes_esperadas:
                if not isinstance(item, dict):
                    raise SQLGenerationError(
                        "Agregação inválida na interpretação."
                    )
                funcao, campo = item.get("funcao"), item.get("campo")
                if not isinstance(funcao, str) or not isinstance(campo, str):
                    raise SQLGenerationError(
                        "Função ou campo de agregação inválido."
                    )
                try:
                    projecao = sqlglot.parse_one(
                        f"SELECT {funcao}({campo})", read="mysql"
                    ).expressions[0]
                    assinatura = extrair_assinatura(projecao)
                except SQLGenerationError:
                    raise
                except Exception as exc:
                    raise SQLGenerationError(
                        "Agregação inválida na interpretação."
                    ) from exc
                if assinatura[2] is None:
                    raise SQLGenerationError(
                        "Função de agregação não reconhecida."
                    )
                assinaturas_esperadas.add(assinatura)

            assinaturas_encontradas = {
                assinatura for assinatura in campos_encontrados
                if assinatura[2] is not None
            }
            if assinaturas_encontradas != assinaturas_esperadas:
                raise SQLGenerationError(
                    "As agregações SQL não correspondem às solicitadas."
                )
