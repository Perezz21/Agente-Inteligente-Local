"""Resolve referências no catálogo descoberto e valida a interpretação do pedido."""
import re
from collections import defaultdict

from src.agente.esquema_interpretacao import OPERADORES_FILTRO
from src.agente.relacionamentos import (
    chaves_do_catalogo, menciona, palavras, planejar_relacoes, primeira_tabela_citada,
    tabelas_mencionadas,
)

_NOME = r"[A-Za-z_]\w*"
_REFERENCIA = re.compile(rf"{_NOME}\.{_NOME}")
_PROJECAO = re.compile(
    rf"(?:(?P<funcao>AVG|SUM|MIN|MAX|COUNT)\(\s*)?"
    rf"(?P<coluna>(?:{_NOME}\.)?{_NOME})(?(funcao)\s*\))", re.IGNORECASE,
)
# Tipos do MySQL (COLUMN_TYPE) que só guardam números.
_TIPO_NUMERICO = re.compile(
    r"\s*(tinyint|smallint|mediumint|int|integer|bigint|decimal|numeric|dec|fixed|"
    r"float|double|real|bit|bool|boolean)\b", re.IGNORECASE,
)


def _parece_numero(texto: str) -> bool:
    try:
        float(texto.strip().replace(",", "."))
    except ValueError:
        return False
    return True


_TIPO_TEXTO = re.compile(r"\s*(char|varchar|tinytext|text|mediumtext|longtext|enum|set)\b",
                         re.IGNORECASE)


def _colunas_compativeis(tabela, dados_tabela, valor):
    """Colunas da tabela cujo tipo combina com o valor do filtro (ou todas)."""
    if isinstance(valor, str) and not _parece_numero(valor):
        padrao = _TIPO_TEXTO
    elif isinstance(valor, (int, float)) and not isinstance(valor, bool):
        padrao = _TIPO_NUMERICO
    else:
        padrao = None
    saida = []
    for coluna in dados_tabela["colunas"]:
        tipo = coluna.get("tipo")
        if padrao is None or not isinstance(tipo, str) or padrao.match(tipo):
            saida.append(f"{tabela}.{coluna['nome']}")
    return saida


def _filtro_de_texto_na_tabela_citada(chave, campo, valor, tabelas, chaves, nomes):
    """Corrige texto ligado a uma chave numérica da tabela que o pedido cita.

    Exemplo genérico: {"genero": "Drama"} ligado a filme_genero.genero_id,
    chave estrangeira para genero. Só corrige quando (1) o valor é texto não
    numérico, (2) a coluna escolhida é uma FK numérica de outra tabela, (3) a
    chave do pedido cita a tabela de destino dessa FK, e (4) essa tabela tem
    uma única coluna de texto. Fora disso devolve None e as regras normais
    valem (recusa com mensagem).
    """
    if not isinstance(valor, str) or _parece_numero(valor) or not isinstance(campo, str):
        return None
    if "." not in campo:
        return None
    tabela, nome = campo.split(".", 1)
    reais = {t.casefold(): t for t in tabelas}
    dados = tabelas.get(reais.get(tabela.casefold(), ""))
    if dados is None:
        return None
    tipo = next((c.get("tipo") for c in dados["colunas"] if c["nome"].casefold() == nome.casefold()), None)
    if not isinstance(tipo, str) or not _TIPO_NUMERICO.match(tipo):
        return None
    citadas = tabelas_mencionadas(chave, nomes)
    destino = None
    if tabela.casefold() not in citadas:
        for componentes in chaves.values():
            for r in componentes:
                if r["origem"].casefold() == campo.casefold():
                    alvo = r["destino"].split(".")[0].casefold()
                    if alvo in citadas:
                        destino = alvo
    if destino is None:
        return None
    nome_tabela = reais[destino]
    texto = [c["nome"] for c in tabelas[nome_tabela]["colunas"]
             if isinstance(c.get("tipo"), str) and _TIPO_TEXTO.match(c["tipo"])]
    if len(texto) != 1:
        return None
    return f"{nome_tabela}.{texto[0]}"


def _validar_tipo_do_filtro(chave, coluna, valor, operador, tabelas, chaves):
    """Recusa texto não numérico comparado com coluna numérica.

    Exemplo genérico: o nome de uma cidade ligado à chave estrangeira cidade_id.
    O MySQL converteria o texto para 0 e a consulta voltaria vazia ou errada,
    sem erro. O tipo vem do catálogo lido do banco; sem tipo, nada é checado.
    """
    if not isinstance(valor, str) or operador == "ANO_IGUAL" or _parece_numero(valor):
        return
    tabela, nome = coluna.split(".")
    tipo = next((c.get("tipo") for t, d in tabelas.items() if t.casefold() == tabela.casefold()
                 for c in d["colunas"] if c["nome"].casefold() == nome.casefold()), None)
    if not isinstance(tipo, str) or not _TIPO_NUMERICO.match(tipo):
        return
    destino = next((r["destino"] for componentes in chaves.values() for r in componentes
                    if r["origem"].casefold() == coluna.casefold()), None)
    if destino is not None:
        tabela_destino = destino.split(".")[0]
        raise ValueError(
            f"O valor do filtro {chave!r} é texto, mas {coluna} é numérica ({tipo}), "
            f"chave estrangeira para {destino}. Use uma coluna de texto de {tabela_destino} "
            f"e inclua a relação {coluna} -> {destino}."
        )
    raise ValueError(
        f"O valor do filtro {chave!r} é texto, mas {coluna} é numérica ({tipo}). "
        "Use uma coluna de texto que descreva esse valor."
    )


_TERMOS_ID = {"id", "identificador", "identificacao", "chave", "numero", "codigo",
              "identifier", "key", "number", "code"}


def _e_chave_primaria(coluna, dados_tabela):
    return any(c["nome"].casefold() == coluna and str(c.get("chave", "")).upper() == "PRI"
               for c in dados_tabela["colunas"])


def _validar_papel_identificador(pedido, tabela, coluna, dados_tabela, valor=None):
    termos = set(palavras(pedido)) - set(palavras(tabela))
    # Um filtro cuja chave é só o nome da tabela e cujo valor é um inteiro
    # (por exemplo {"pedido": 101}) aponta a chave primária dessa tabela.
    if (not termos and isinstance(valor, int) and not isinstance(valor, bool)
            and _e_chave_primaria(coluna, dados_tabela)):
        return
    if coluna == "id" and not termos.intersection(_TERMOS_ID):
        raise ValueError(f"O pedido {pedido!r} não identifica a coluna {tabela}.id.")
    rotulos = termos & {"numero", "codigo", "number", "code"}
    if not rotulos:
        return
    candidatas = [c["nome"] for c in dados_tabela["colunas"] if rotulos.intersection(palavras(c["nome"]))]
    descritas = [c for c in candidatas if menciona(pedido, c)]
    opcoes = descritas or candidatas
    if opcoes and (len(opcoes) != 1 or coluna != opcoes[0].casefold()):
        raise ValueError(f"Especifique a coluna para {pedido!r}. Opções do catálogo: "
                         + ", ".join(f"{tabela}.{c}" for c in opcoes))


def resolver_mapeamento(candidato: dict, requisicao: dict, estrutura: dict, *, notificar=None) -> dict:
    """Devolve uma cópia canônica ou um diagnóstico para a próxima tentativa."""
    tabelas = estrutura.get("tabelas", {})
    if not tabelas:
        raise ValueError("Banco sem tabelas visíveis para mapear a requisição.")
    nomes = {t.casefold() for t in tabelas}
    colunas = defaultdict(list)
    for tabela, dados in tabelas.items():
        for coluna in dados["colunas"]:
            colunas[coluna["nome"].casefold()].append(f"{tabela}.{coluna['nome']}")

    tabelas_entidade = tabelas_mencionadas(requisicao["entidade"], nomes, entidade=True)
    if len(tabelas_entidade) != 1:
        tabelas_entidade.clear()

    # Reúna pistas antes de resolver o primeiro campo. A ordem do JSON e a
    # lista de tabelas sugerida pelo modelo não determinam o contexto.
    descricoes = [*requisicao["campos"], *requisicao.get("filtros", {}),
                  *requisicao.get("agrupamento", []),
                  *(a["campo"] for a in requisicao.get("agregacoes", []))]
    contexto = set(tabelas_entidade)
    for descricao in descricoes:
        if _REFERENCIA.fullmatch(descricao):
            tabela, nome = descricao.casefold().split(".")
            if any(c.casefold() == descricao.casefold() for c in colunas.get(nome, [])):
                contexto.add(tabela)
        else:
            citadas = tabelas_mencionadas(descricao, nomes)
            contexto.update(citadas)
            if not citadas:
                atributos = tabelas_mencionadas(descricao, colunas, entidade=True)
                origens = {c.split(".")[0].casefold() for atributo in atributos for c in colunas[atributo]}
                if len(origens) == 1:
                    contexto.update(origens)

    vizinhas = defaultdict(set)
    chaves_catalogo = chaves_do_catalogo(estrutura)
    for componentes in chaves_catalogo.values():
        a, b = (componentes[0][lado].split(".")[0].casefold() for lado in ("origem", "destino"))
        vizinhas[a].add(b)
        vizinhas[b].add(a)

    def resolver(campo: str, pedido: str, *, contagem=False, valor=None, filtro=False) -> str:
        if not isinstance(campo, str):
            raise ValueError("A coluna interpretada deve ser texto.")
        abreviado = campo.rsplit(".", 1)[-1].casefold()
        opcoes = colunas.get(abreviado, [])
        chave = pedido.strip().casefold()
        tabelas_descritas = set()
        if _REFERENCIA.fullmatch(chave):
            fisicas = colunas.get(chave.split(".")[1], [])
            if not any(c.casefold() == chave for c in fisicas):
                raise ValueError(f"Referência física inexistente no catálogo: {pedido!r}.")
            if campo.casefold() not in (chave, chave.split(".")[1]):
                raise ValueError(f"Para a chave explícita {pedido!r}, use a coluna {chave}.")
            opcoes = [c for c in opcoes if c.casefold() == chave]
        elif chave in colunas and chave != abreviado:
            raise ValueError(f"Coluna divergente para o campo solicitado {pedido!r}.")
        else:
            tabelas_descritas = tabelas_mencionadas(pedido, nomes)
            locais = [c for c in opcoes if c.split(".")[0].casefold() in tabelas_descritas]
            if len(locais) > 1:
                # O texto cita várias tabelas que têm essa coluna: o atributo
                # pertence à primeira tabela citada depois dele.
                primeira = primeira_tabela_citada(
                    pedido, {c.split(".")[0].casefold() for c in locais})
                if primeira is not None:
                    locais = [c for c in locais if c.split(".")[0].casefold() == primeira]
            if locais:
                if len(locais) > 1:
                    raise ValueError(f"Campo ambíguo para {pedido!r}. Opções do catálogo: "
                                     + ", ".join(sorted(locais)))
                opcoes = locais
            elif tabelas_descritas and "." not in campo and not (
                set(palavras(abreviado)) & set(palavras(pedido))
            ):
                raise ValueError(f"A coluna abreviada {campo!r} não pertence à tabela "
                                 f"indicada em {pedido!r}. Verifique a referência no catálogo.")
            elif len(opcoes) > 1:
                # Um identificador genérico exige a entidade ou uma indicação
                # no próprio campo. Para outros atributos, cruze as pistas.
                ancoras = tabelas_entidade if abreviado in _TERMOS_ID else contexto
                contextual = [c for c in opcoes if c.split(".")[0].casefold() in ancoras]
                if not contextual and "." in campo and abreviado not in _TERMOS_ID:
                    # Uma sugestão qualificada só ganha apoio estrutural se a
                    # candidata ligar diretamente duas tabelas citadas no pedido.
                    contextual = [c for c in opcoes if
                                  len(vizinhas[c.split(".")[0].casefold()] & contexto) >= 2]
                if len(contextual) != 1 or (abreviado in _TERMOS_ID and chave != abreviado):
                    raise ValueError(f"Campo ambíguo para {pedido!r}. Opções do catálogo: "
                                     + ", ".join(sorted(opcoes)))
                opcoes = contextual
        if (filtro and tabelas_descritas and "." in campo and len(opcoes) == 1
                and opcoes[0].split(".")[0].casefold() not in tabelas_descritas):
            # A chave do filtro cita uma tabela, e a coluna é de outra. Só vale
            # se for uma FK que aponta para a tabela citada.
            aponta = any(r["origem"].casefold() == opcoes[0].casefold()
                         and r["destino"].split(".")[0].casefold() in tabelas_descritas
                         for componentes in chaves_catalogo.values() for r in componentes)
            if not aponta:
                opcoes = []
        antes_da_escolha = list(opcoes)
        if "." in campo:
            opcoes = [c for c in opcoes if c.casefold() == campo.casefold()]
        if not opcoes and "." in campo and tabelas_descritas:
            # O pedido cita uma tabela e o modelo escolheu coluna de outra.
            # Mostre colunas da tabela citada com tipo compatível com o valor.
            sugestoes = []
            for tabela_citada in sorted(tabelas_descritas):
                nome_real = next((t for t in tabelas if t.casefold() == tabela_citada), None)
                if nome_real is not None:
                    sugestoes += _colunas_compativeis(nome_real, tabelas[nome_real], valor)
            if sugestoes:
                raise ValueError(
                    f"O pedido {pedido!r} indica a tabela "
                    f"{', '.join(sorted(tabelas_descritas))}, mas a coluna escolhida foi "
                    f"{campo!r}. Colunas compatíveis da tabela indicada: "
                    + ", ".join(sugestoes) + ". As relações necessárias são montadas a partir dela."
                )
        if not opcoes and antes_da_escolha:
            raise ValueError(
                f"A coluna {campo!r} não corresponde ao contexto de {pedido!r}. "
                f"Opções do catálogo: {', '.join(sorted(antes_da_escolha))}."
            )
        if len(opcoes) != 1:
            alternativas = ", ".join(sorted(opcoes)) or "nenhuma coluna compatível"
            raise ValueError(f"Confira {pedido!r} e a coluna {campo!r}. Opções: {alternativas}.")
        resolvida = opcoes[0]
        if contagem:
            return resolvida
        tabela = resolvida.split(".")[0]
        if not _REFERENCIA.fullmatch(chave) and chave != abreviado:
            _validar_papel_identificador(pedido, tabela, abreviado, tabelas[tabela], valor)
        if not _REFERENCIA.fullmatch(chave) and not menciona(pedido, abreviado):
            alternativas = [f"{tabela}.{c['nome']}" for c in tabelas[tabela]["colunas"]
                            if c["nome"].casefold() != abreviado and menciona(pedido, c["nome"])]
            if alternativas:
                raise ValueError(f"Confira a coluna indicada por {pedido!r}: {', '.join(alternativas)}.")
        return resolvida

    selecionados = candidato["campos_solicitados"]
    if not selecionados:
        raise ValueError("Nenhuma coluna foi identificada para a requisição.")
    if not candidato["tabelas_identificadas"] or any(
        not isinstance(t, str) or t.casefold() not in nomes for t in candidato["tabelas_identificadas"]
    ):
        raise ValueError("Tabela não identificada ou inexistente no esquema.")
    projecoes = []
    agregacoes = {(a["funcao"].upper(), a["campo"].casefold())
                  for a in requisicao.get("agregacoes", [])}
    necessarias = set(tabelas_entidade)
    for pedido, campo in zip(requisicao["campos"], selecionados):
        expr = _PROJECAO.fullmatch(campo) if isinstance(campo, str) else None
        if not expr or expr["coluna"].split(".")[-1].casefold() not in colunas:
            raise ValueError(f"Campo solicitado inexistente ou inválido: {campo!r}.")
        funcao = (expr["funcao"] or "").upper()
        referencia = pedido
        if funcao and not _REFERENCIA.fullmatch(pedido) and pedido.casefold() not in colunas:
            # O contrato já pode identificar a coluna física para a expressão natural.
            terminal = expr["coluna"].rsplit(".", 1)[-1].casefold()
            declaradas = [c for f, c in agregacoes if f == funcao and c.split(".")[-1] == terminal]
            if len(declaradas) == 1:
                referencia = declaradas[0]
        coluna = resolver(expr["coluna"], referencia, contagem=funcao == "COUNT")
        if expr["funcao"] and (_REFERENCIA.fullmatch(pedido) or pedido.casefold() in colunas):
            if (expr["funcao"].upper(), coluna.casefold()) not in agregacoes:
                raise ValueError(f"Agregação não solicitada para a coluna explícita {pedido!r}.")
        necessarias.add(coluna.split(".")[0].casefold())
        projecoes.append(f"{expr['funcao'].upper()}({coluna})" if expr["funcao"] else coluna)
    if len(selecionados) != len(requisicao["campos"]):
        raise ValueError("Quantidade de campos interpretados difere da requisição.")

    # O contrato já declara a agregação (por exemplo MAX de medicoes.vazao_m3_s).
    # Se o modelo associou o campo à mesma coluna sem a função, e nenhum outro
    # campo atende essa agregação, aplique a função declarada. Só há troca
    # quando existe uma única projeção simples daquela coluna.
    atuais = {p.casefold() for p in projecoes}
    for funcao_declarada, coluna_declarada in sorted(agregacoes):
        if f"{funcao_declarada}({coluna_declarada})".casefold() in atuais:
            continue
        simples = [i for i, p in enumerate(projecoes) if p.casefold() == coluna_declarada]
        if len(simples) == 1:
            indice = simples[0]
            projecoes[indice] = f"{funcao_declarada}({projecoes[indice]})"
            atuais = {p.casefold() for p in projecoes}

    pedidos = requisicao.get("filtros", {})
    pendentes = set(pedidos)
    filtros = []
    ajustes = []
    for filtro in candidato["filtros"]:
        if not pedidos:
            raise ValueError("O modelo criou filtros que não foram solicitados.")
        if not isinstance(filtro, dict):
            raise ValueError("Filtro com estrutura inválida.")
        chave = filtro.get("chave_pedida")
        if not isinstance(chave, str) or chave not in pendentes:
            raise ValueError("Filtro sem correspondência única com uma chave da requisição.")
        if filtro.get("operador") not in OPERADORES_FILTRO:
            raise ValueError("Operador de filtro não suportado.")
        valor = filtro.get("valor")
        if type(valor) is not type(pedidos[chave]) or valor != pedidos[chave]:
            raise ValueError(f"Valor ou tipo alterado no filtro {chave!r}.")
        corrigida = _filtro_de_texto_na_tabela_citada(
            chave, filtro.get("campo"), valor, tabelas, chaves_catalogo, nomes)
        if corrigida is not None:
            ajustes.append(f"Filtro {chave!r} ajustado de {filtro.get('campo')} para {corrigida}.")
            filtro = {**filtro, "campo": corrigida}
        coluna = resolver(filtro.get("campo"), chave, valor=valor, filtro=True)
        _validar_tipo_do_filtro(chave, coluna, valor, filtro["operador"], tabelas, chaves_catalogo)
        filtros.append({**filtro, "campo": coluna})
        necessarias.add(coluna.split(".")[0].casefold())
        pendentes.remove(chave)

    if pendentes:
        raise ValueError(f"Filtros solicitados ausentes: {sorted(pendentes)}.")
    if notificar:
        notificar("Planejamento dos relacionamentos")
    usadas, relacoes = planejar_relacoes(necessarias, candidato["relacionamentos_necessarios"],
                                          estrutura, requisicao)
    observacoes = candidato.get("observacoes")
    if ajustes:
        # Deixa registrado, na interpretação mostrada ao usuário, o que o
        # agente corrigiu na resposta do modelo.
        observacoes = " ".join(filter(None, [observacoes if isinstance(observacoes, str) else "",
                                              *ajustes]))
    return {**candidato, "campos_solicitados": projecoes, "filtros": filtros,
            "tabelas_identificadas": usadas, "relacionamentos_necessarios": relacoes,
            "observacoes": observacoes}


def validar_mapeamento(candidato: dict, requisicao: dict, estrutura: dict) -> str | None:
    """Compatibilidade para chamadas que só pedem a mensagem de validação."""
    try:
        resolver_mapeamento(candidato, requisicao, estrutura)
    except ValueError as exc:
        return str(exc)
    return None
