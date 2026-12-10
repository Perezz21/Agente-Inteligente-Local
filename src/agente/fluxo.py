"""Fluxo reutilizável do agente: interpretação, SQL e consulta MySQL."""

import json
import os
from time import perf_counter

from jsonschema import Draft202012Validator
from typing import Any

from src.agente.interpretacao import completar_interpretacao
from src.agente.contrato_requisicao import compactar_requisicao_validada, validar_requisicao
from src.agente.esquema_interpretacao import (
    ESQUEMA_INTERPRETACAO, ESQUEMA_OPERACAO, OPERADORES_FILTRO,
)
from src.agente.validacao_mapeamento import resolver_mapeamento
from src.agente.sql_generator import SQLGenerator, SQLGenerationError


_FORMATO = Draft202012Validator(ESQUEMA_INTERPRETACAO)


class RequisicaoForaDoEscopo(ValueError):
    """A requisição pede uma operação que não é recuperação de registros."""


def montar_prompt_classificacao(requisicao: dict) -> str:
    """Prompt curto, sem catálogo: decide apenas se o pedido é de leitura."""
    return (
        "Você classifica requisições enviadas a um agente que APENAS consulta "
        "registros existentes em um banco de dados. O agente não cria, não "
        "altera e não remove dados.\n"
        "Leia a entidade, cada campo e cada filtro da REQUISICAO.\n"
        "- operacao = leitura: todas as partes descrevem informações a consultar.\n"
        "- operacao = nao_leitura: alguma parte pede uma ação sobre os dados, "
        "como criar, modificar, atribuir um novo valor, remover ou executar algo.\n"
        "Um termo que apenas descreve um dado continua sendo leitura.\n"
        "Exemplos (de outro domínio):\n"
        '{"entidade":"clientes","campos":["e-mail do cliente","data de exclusão do cadastro"],'
        '"filtros":{"situação":"cancelado"}} -> leitura\n'
        '{"entidade":"produtos","campos":["definir o preço como 10"],"filtros":{}} -> nao_leitura\n'
        '{"entidade":"remover clientes inativos","campos":["nome do cliente"],"filtros":{}} -> nao_leitura\n'
        "Em motivo, descreva em uma frase o que a requisição pede.\n"
        "REQUISICAO:\n"
        + json.dumps(requisicao, ensure_ascii=False, separators=(",", ":"))
    )


def _depurar_interpretacao(tentativa: int, conteudo: Any, motivo: str) -> None:
    """Com AGENTE_DEPURAR_SQL=1, mostra no terminal por que a tentativa foi recusada.

    A resposta do modelo pode conter valores dos filtros. Por isso só aparece
    quando a depuração local é ligada, e não é gravada nas métricas.
    """
    if os.getenv("AGENTE_DEPURAR_SQL") != "1":
        return
    print(f"\nINTERPRETAÇÃO REJEITADA - TENTATIVA {tentativa}")
    print(f"Motivo: {motivo}")
    if conteudo:
        print("Resposta bruta do modelo:")
        print(conteudo)


def classificar_operacao(requisicao: dict, modelo: Any, *, tentativas: int = 2) -> dict:
    """Pergunta ao modelo, em chamada isolada, se a requisição é de leitura.

    Retorna a classificação aprovada. Se a resposta não puder ser lida após
    as tentativas, a requisição é recusada (falha fechada).
    """
    prompt = montar_prompt_classificacao(requisicao)
    validador = Draft202012Validator(ESQUEMA_OPERACAO)
    inicio = perf_counter()
    for tentativa in range(1, tentativas + 1):
        resultado = modelo.generate(
            prompt=prompt, max_tokens=200, json_mode=True,
            json_schema=ESQUEMA_OPERACAO,
        )
        try:
            resposta = json.loads(resultado.content)
        except (json.JSONDecodeError, TypeError):
            continue
        if next(validador.iter_errors(resposta), None) is not None:
            continue
        return {
            "operacao": resposta["operacao"],
            "motivo": resposta["motivo"].strip()[:500],
            "tentativas": tentativa,
            "tempo_segundos": perf_counter() - inicio,
            "tokens_entrada": resultado.prompt_tokens,
            "tokens_gerados": resultado.generated_tokens,
        }
    raise ValueError(
        "Não foi possível verificar se a requisição é de leitura. "
        "Nenhuma consulta foi executada."
    )


def montar_prompt(requisicao: dict, estrutura: dict) -> str:
    """Prompt compacto: metadados são referências, não campos a devolver."""
    catalogo = {
        nome: [coluna["nome"] for coluna in dados.get("colunas", [])]
        for nome, dados in estrutura.get("tabelas", {}).items()
    }
    relacionamentos = estrutura.get("relacionamentos", [])
    return (
        "TAREFA: interpretar APENAS a REQUISICAO abaixo para MySQL.\n"
        "ESCOPO: o agente apenas recupera registros existentes (leitura). "
        "Se a requisição pedir para criar, inserir, alterar, atualizar, "
        "remover ou apagar dados, ou qualquer operação que não seja consultar "
        "registros, retorne status fora_do_escopo, deixe campos_solicitados, "
        "filtros e relacionamentos_necessarios vazios e explique o motivo em "
        "observacoes. Termos que apenas descrevem dados (por exemplo, uma data "
        "de cancelamento ou um status 'excluído') continuam sendo leitura.\n"
        "O CATALOGO é um inventário de tabelas e colunas, NÃO é a resposta.\n"
        "Não liste todas as tabelas ou colunas do catálogo.\n"
        "Para cada campo pedido, escolha uma coluna existente no formato "
        "tabela.coluna; para agregações use FUNCAO(tabela.coluna).\n"
        "Use só as tabelas necessárias, sem filtros ou JOINs adicionais.\n"
        "FILTROS SÃO OPCIONAIS: ausência de filtros significa consultar todos "
        "os registros correspondentes, não é ambiguidade.\n"
        "Se não houver filtros na requisição, retorne filtros: [] e "
        "NÃO invente condições WHERE.\n"
        "Se o campo pedido tiver correspondência clara no catálogo, retorne "
        "status sucesso mesmo sem um valor ou filtro específico.\n"
        "Use status ambiguo somente se não conseguir escolher uma coluna "
        "ou relacionamento com segurança.\n"
        "O campo status será 'ambiguo' se não for possível mapear.\n"
        "Retorne somente o JSON de interpretação com as chaves "
        "tabelas_identificadas, campos_solicitados, filtros, "
        "relacionamentos_necessarios, status e observacoes.\n"
        "Mantenha os campos na ordem do pedido e respeite identificadores explícitos. "
        "Mapeie cada chave de filtros exatamente uma vez, preservando valor e tipo. "
        "Formato dos filtros: {chave_pedida, campo, operador, valor}. "
        "Em operador use somente um destes valores: "
        + ", ".join(OPERADORES_FILTRO) + ". "
        "Para filtrar pelo ano de uma coluna de data, use ANO_IGUAL com o "
        "ano como valor. "
        "Copie chave_pedida literalmente da requisição. Em campo escreva sempre "
        "tabela.coluna, inclusive para filtros. Se a chave pedida já nomeia "
        "uma coluna qualificada do catálogo, preserve essa referência. Se o "
        "termo puder identificar várias colunas, explique a ambiguidade. "
        "Use as FKs do catálogo, incluindo as tabelas intermediárias necessárias. "
        "Para uma chave estrangeira composta, inclua todos os pares da restrição. "
        "Formato dos JOINs: {origem, destino}.\n"
        "CATALOGO (não copiar para a resposta):\n"
        + json.dumps(
            {"tabelas_colunas": catalogo, "relacionamentos": relacionamentos},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        + "\nREQUISICAO DO USUARIO (objetivo prioritário):\n"
        + json.dumps(requisicao, ensure_ascii=False, separators=(",", ":"))
        + "\nResponda somente ao objetivo da REQUISICAO, nunca descreva o CATALOGO."
    )


def executar_requisicao(
    requisicao: dict[str, Any],
    estrutura: dict[str, Any],
    modelo: Any,
    banco: Any,
    *, progresso: dict | None = None,
) -> dict[str, Any]:
    """Executa uma requisição JSON com dependências já inicializadas.

    O banco deve estar conectado. A função não faz input/print nem encerra
    a conexão, permitindo execução automatizada e testes com mocks.
    """
    return _executar_requisicao_validada(
        validar_requisicao(requisicao), estrutura, modelo, banco, progresso=progresso
    )


def _executar_requisicao_validada(
    requisicao: dict[str, Any], estrutura: dict[str, Any], modelo: Any, banco: Any,
    *, progresso: dict | None = None, notificar=None,
) -> dict[str, Any]:
    """Uso interno após a validação da entrada."""
    if progresso is None:
        progresso = {}
    progresso["etapa"] = "interpretacao"
    inicio = perf_counter()
    requisicao = compactar_requisicao_validada(requisicao)
    if notificar:
        notificar("Interpretação da requisição · classificação da operação")
    classificacao = classificar_operacao(requisicao, modelo)
    if classificacao["operacao"] != "leitura":
        motivo = classificacao["motivo"]
        raise RequisicaoForaDoEscopo(
            "Requisição fora do escopo de leitura do agente."
            + (f" Motivo informado: {motivo}" if motivo else "")
            + " Nenhuma consulta foi executada."
        )
    prompt = montar_prompt(requisicao, estrutura)
    obrigatorios = set(ESQUEMA_INTERPRETACAO["required"])
    interpretacao = None
    erro_interpretacao = "O modelo não retornou JSON válido."
    resultado_modelo = None
    tentativas_interpretacao = 0
    for tentativa in range(1, 3):
        tentativas_interpretacao = tentativa
        progresso["tentativas_interpretacao"] = tentativa
        prompt_tentativa = prompt
        if tentativa > 1:
            _depurar_interpretacao(
                tentativa - 1, getattr(resultado_modelo, "content", None), erro_interpretacao
            )
            prompt_tentativa += (
                "\nA interpretação anterior foi rejeitada: "
                + erro_interpretacao
                + "\nRefaça somente o mapeamento solicitado, "
                "usando nomes qualificados tabela.coluna do catálogo. Para um filtro, "
                "conserve chave_pedida, operador e valor. Se o pedido não "
                "distinguir as opções, use status ambiguo e indique a dúvida."
            )
        if notificar:
            notificar(f"Interpretação da requisição · tentativa {tentativa}")
        resultado_modelo = modelo.generate(
            prompt=prompt_tentativa,
            max_tokens=1200,
            json_mode=True,
            json_schema=ESQUEMA_INTERPRETACAO,
        )
        try:
            candidato = json.loads(resultado_modelo.content)
        except (json.JSONDecodeError, TypeError):
            erro_interpretacao = "O modelo não retornou JSON válido."
            continue
        if not isinstance(candidato, dict):
            erro_interpretacao = "A interpretação deve ser um objeto JSON."
            continue
        faltantes = obrigatorios - candidato.keys()
        if faltantes:
            erro_interpretacao = (
                f"Campos obrigatórios ausentes na interpretação: {sorted(faltantes)}"
            )
            continue
        if not (
            isinstance(candidato["tabelas_identificadas"], list)
            and isinstance(candidato["campos_solicitados"], list)
            and isinstance(candidato["filtros"], list)
            and isinstance(candidato["relacionamentos_necessarios"], list)
            and isinstance(candidato["status"], str)
            and isinstance(candidato["observacoes"], str)
        ):
            erro_interpretacao = "Tipos inválidos na interpretação JSON."
            continue
        if candidato["status"] == "fora_do_escopo":
            # Recusa definitiva: não há nova tentativa, para que um pedido
            # indevido não seja reformulado como consulta.
            motivo = candidato["observacoes"].strip()[:500]
            raise RequisicaoForaDoEscopo(
                "Requisição fora do escopo de leitura do agente."
                + (f" Motivo informado: {motivo}" if motivo else "")
                + " Nenhuma consulta foi executada."
            )
        if candidato["status"] != "sucesso":
            observacoes = candidato["observacoes"].strip()
            erro_interpretacao = (
                f"Interpretação com status {candidato['status']!r}."
                + (f" Motivo informado: {observacoes[:500]}" if observacoes else
                   " O modelo não informou uma justificativa.")
            )
            continue
        try:
            candidato = resolver_mapeamento(candidato, requisicao, estrutura, notificar=notificar)
            erro_formato = next(_FORMATO.iter_errors(candidato), None)
            if erro_formato is not None:
                caminho = ".".join(map(str, erro_formato.absolute_path)) or "raiz"
                raise ValueError(f"Formato inesperado no campo {caminho} da interpretação.")
            interpretacao = completar_interpretacao(requisicao, candidato, estrutura)
        except ValueError as erro:
            erro_interpretacao = str(erro)
            continue
        break

    if interpretacao is None:
        _depurar_interpretacao(
            tentativas_interpretacao, getattr(resultado_modelo, "content", None), erro_interpretacao
        )
        raise ValueError(erro_interpretacao + " Após 2 tentativas.")

    fim_interpretacao = perf_counter()

    progresso.update(etapa="geracao_sql", tempo_interpretacao_segundos=fim_interpretacao - inicio)
    if notificar:
        notificar("Geração e validação SQL")
    gerador = SQLGenerator(modelo)
    try:
        consulta = gerador.generate(
            interpretacao=interpretacao, estrutura=estrutura
        )
    except SQLGenerationError as erro:
        progresso.update(etapa=erro.etapa, tentativas_sql=erro.tentativas_sql,
                         sql_sintaticamente_valida=erro.sintaxe)
        # Diagnóstico seguro: mostra mapeamentos, sem expor valores de filtros.
        tabelas = interpretacao.get("tabelas_identificadas", [])
        campos = interpretacao.get("campos_solicitados", [])
        filtros = [
            item.get("campo") for item in interpretacao.get("filtros", [])
            if isinstance(item, dict)
        ]
        raise SQLGenerationError(
            f"{erro}\nInterpretação recebida pelo gerador:"
            f"\nTabelas: {tabelas!r}"
            f"\nCampos: {campos!r}"
            f"\nColunas dos filtros: {filtros!r}",
            etapa=erro.etapa, sintaxe=erro.sintaxe, tentativas_sql=erro.tentativas_sql,
        ) from erro
    fim_geracao_sql = perf_counter()

    progresso.update(etapa="execucao_mysql", sql_aprovada=True, sql_sintaticamente_valida=True,
                     tentativas_sql=consulta.get("tentativas_sql"),
                     tempo_geracao_sql_segundos=fim_geracao_sql - fim_interpretacao)
    if notificar:
        notificar("Execução da consulta")
    registros = banco.execute_select(
        consulta=consulta["consulta_sql"],
        parametros=consulta["parametros"],
    )
    fim_execucao = perf_counter()

    progresso.update(consulta_executada=True, tempo_execucao_mysql_segundos=fim_execucao - fim_geracao_sql)

    return {
        "interpretacao": interpretacao,
        "consulta_sql": consulta["consulta_sql"],
        "parametros": consulta["parametros"],
        "registros": registros,
        "total_registros": len(registros),
        "metricas": {
            "tempo_total_segundos": fim_execucao - inicio,
            "tempo_interpretacao_segundos": fim_interpretacao - inicio,
            "tempo_geracao_sql_segundos": fim_geracao_sql - fim_interpretacao,
            "tempo_execucao_mysql_segundos": fim_execucao - fim_geracao_sql,
            "tentativas_sql": consulta.get("tentativas_sql"),
            "tentativas_interpretacao": tentativas_interpretacao,
            "classificacao_operacao": {
                chave: classificacao[chave]
                for chave in ("tentativas", "tempo_segundos", "tokens_entrada", "tokens_gerados")
            },
            "interpretacao": {
                "carregamento_segundos": resultado_modelo.load_seconds,
                "processamento_prompt_segundos": (
                    resultado_modelo.prompt_eval_seconds
                ),
                "geracao_segundos": resultado_modelo.generation_seconds,
                "tokens_entrada": resultado_modelo.prompt_tokens,
                "tokens_gerados": resultado_modelo.generated_tokens,
            },
        },
    }
