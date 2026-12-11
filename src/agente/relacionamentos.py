"""Planeja ligações entre tabelas usando somente as FKs do catálogo recebido."""
import re
import unicodedata
from collections import defaultdict, deque


def palavras(texto: str) -> tuple[str, ...]:
    texto = unicodedata.normalize("NFKD", texto.casefold())
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    return tuple(re.findall(r"[^\W_]+", texto))


def _termos(texto):
    return tuple(p for p in palavras(texto) if p not in {"de", "do", "da", "dos", "das"})


def _plural(singular, plural):
    if singular.endswith("ao"):
        return plural in {singular[:-2] + fim for fim in ("oes", "aes", "aos")}
    if singular.endswith("m"):
        return plural == singular[:-1] + "ns"
    if singular.endswith(("r", "z", "s")):
        return plural == singular + "es"
    if singular.endswith("il"):
        return plural == singular[:-1] + "s"
    if singular.endswith("l"):
        return plural == singular[:-1] + "is"
    return plural == singular + "s"


def _ocorrencias(frase, termo):
    for i in range(len(frase) - len(termo) + 1):
        if termo and all(a == b or _plural(a, b) or _plural(b, a)
                         for a, b in zip(frase[i:], termo)):
            yield (i, i + len(termo))


def menciona(texto: str, nome: str) -> bool:
    return any(_ocorrencias(_termos(texto), _termos(nome)))


def tabelas_mencionadas(texto, nomes, *, entidade=False):
    """Uma menção composta domina só as menções contidas na mesma posição."""
    if entidade and texto.strip().casefold() in nomes:
        return {texto.strip().casefold()}
    frase = _termos(texto)
    ocorrencias = [(t, i, j) for t in nomes for i, j in _ocorrencias(frase, _termos(t))]
    if entidade:
        return {t for t, i, j in ocorrencias if i == 0 and j == len(frase)}
    return {t for t, i, j in ocorrencias if not any(
        a <= i and j <= b and (i, j) != (a, b) for _, a, b in ocorrencias
    )}


def primeira_tabela_citada(texto: str, candidatas) -> str | None:
    """Tabela citada mais cedo no texto, se só uma ocupa essa posição.

    Em "nome do idioma do filme", o atributo "nome" pertence à primeira tabela
    citada depois dele (idioma); as seguintes só qualificam a anterior.
    """
    frase = _termos(texto)
    posicoes = {}
    for tabela in candidatas:
        inicios = [i for i, _ in _ocorrencias(frase, _termos(tabela))]
        if inicios:
            posicoes[tabela] = min(inicios)
    if not posicoes:
        return None
    menor = min(posicoes.values())
    primeiras = [t for t, i in posicoes.items() if i == menor]
    return primeiras[0] if len(primeiras) == 1 else None


def _ocorrencias_papel(descricoes, papel):
    """Localiza o papel mesmo em nomes compostos gravados sem separador."""
    procurado = "".join(_termos(papel))
    for indice, partes in enumerate(descricoes):
        for inicio in range(len(partes)):
            trecho = ""
            for fim in range(inicio, len(partes)):
                trecho += partes[fim]
                if trecho == procurado:
                    yield (indice, inicio, fim)
                    break
                if not procurado.startswith(trecho):
                    break


def _papeis_indicados(opcoes):
    # "idioma original" especifica a ocorrência de "idioma" na mesma frase.
    # Papéis distintos em frases ou posições diferentes continuam ambíguos.
    trechos = set().union(*(pistas for _, pistas in opcoes.values()))
    especificos = {t for t in trechos if not any(
        u != t and u[0] == t[0] and u[1] <= t[1] and t[2] <= u[2] for u in trechos
    )}
    return {ch for ch, (explicita, pistas) in opcoes.items() if explicita or pistas & especificos}


def par_colunas(origem: str, destino: str) -> frozenset[str]:
    return frozenset((origem.casefold(), destino.casefold()))


def chaves_do_catalogo(estrutura: dict) -> dict:
    """Agrupa componentes da mesma FK; catálogos antigos têm FKs simples."""
    chaves = defaultdict(list)
    for relacao in estrutura.get("relacionamentos", []):
        origem, destino = relacao["origem"], relacao["destino"]
        chave = (origem.split(".")[0], relacao.get("restricao", par_colunas(origem, destino)))
        chaves[chave].append(relacao)
    visiveis = {f"{t}.{c['nome']}".casefold()
                for t, dados in estrutura.get("tabelas", {}).items() for c in dados["colunas"]}
    return {
        frozenset(par_colunas(r["origem"], r["destino"]) for r in componentes): componentes
        for componentes in chaves.values()
        if all(par_colunas(r["origem"], r["destino"]) <= visiveis for r in componentes)
    }


def _caminho(vizinhos, inicio, fim, *, permitidas=None, ignorar=None):
    """Um caminho de FKs; o chamador verifica a unicidade antes de usá-lo."""
    anteriores = {inicio: None}
    fila = deque([inicio])
    while fila:
        atual = fila.popleft()
        if atual == fim:
            caminho = []
            while atual != inicio:
                atual, chave = anteriores[atual]
                caminho.append(chave)
            return caminho
        for vizinho, chave in vizinhos[atual]:
            if vizinho in anteriores or chave == ignorar:
                continue
            if permitidas is None or chave in permitidas:
                anteriores[vizinho] = (atual, chave)
                fila.append(vizinho)
    return None


def _papel_neutro(componentes, destino):
    return any(
        _termos(r["origem"].casefold().split(".")[1].removeprefix("id_").removesuffix("_id"))
        == _termos(destino) for r in componentes
    )


def _papel_proprio(componentes, destino):
    """A coluna da FK só nomeia a tabela destino (municipio_id -> municipios)."""
    for r in componentes:
        papel = _termos(r["origem"].casefold().split(".")[1].removeprefix("id_").removesuffix("_id"))
        alvo = _termos(destino)
        if len(papel) == len(alvo) and all(
                a == b or _plural(a, b) or _plural(b, a) for a, b in zip(papel, alvo)):
            return True
    return False


def _plano_com_intermediarias(inicio, necessarias, extremos, chaves, papeis, permitidas,
                              requisicao, estrutura, referencias):
    """Árvore de FKs da entidade para os pais. Exige que atenda a todas as âncoras."""
    medidas = {a["campo"].split(".")[0].casefold() for a in requisicao.get("agregacoes", [])}
    if medidas - {inicio}:
        return set()

    pais = defaultdict(list)
    sustentadas = set(permitidas)
    indicadas_pedido = set()
    for opcoes in papeis.values():
        indicadas = _papeis_indicados(opcoes)
        indicadas_pedido.update(indicadas)
        candidatas = indicadas if len(indicadas) == 1 else opcoes
        for ch in candidatas:
            origem, destino = extremos[ch]
            pais[origem].append((destino, ch))
            if ch in indicadas or _papel_neutro(chaves[ch], destino):
                sustentadas.add(ch)

    # Uma única travessia descobre pais inclusive fora das tabelas solicitadas.
    anteriores = {inicio: None}
    fila = deque([inicio])
    while fila:
        atual = fila.popleft()
        for pai, ch in pais[atual]:
            if pai not in anteriores:
                anteriores[pai] = (atual, ch)
                fila.append(pai)
    if not necessarias <= anteriores.keys():
        return set()

    plano = set()
    for ancora in necessarias:
        atual = ancora
        while atual != inicio:
            anterior, ch = anteriores[atual]
            if ch in plano:
                break
            plano.add(ch)
            atual = anterior
    tem_intermediaria = any(set(extremos[ch]) - necessarias for ch in plano)
    comprovado = tem_intermediaria and plano <= sustentadas
    catalogo = {t.casefold(): dados for t, dados in estrutura["tabelas"].items()}
    for ch in plano:
        _, destino = extremos[ch]
        # Uma segunda rota dirigida até esse vértice também altera o papel
        # de todos os descendentes no plano, mesmo que ela seja mais longa.
        alternativa = _caminho(pais, inicio, destino, ignorar=ch)
        if alternativa is not None:
            # Uma FK direta de papel neutro (municipio_id -> municipios) é a
            # associação própria da entidade; uma rota alternativa só disputa
            # com ela se alguma FK dessa rota tiver papel indicado no pedido.
            direta_neutra = (
                not tem_intermediaria and _papel_proprio(chaves[ch], destino)
                and not any(c in indicadas_pedido and not _papel_proprio(chaves[c], extremos[c][1])
                            for c in alternativa)
            )
            if medidas and not direta_neutra and (
                    tem_intermediaria or any(set(extremos[c]) - necessarias for c in alternativa)):
                # Um caminho já autorizado entre as âncoras pode esconder
                # outra associação muitos-para-um através de uma intermediária.
                if not any(r["origem"].casefold() in referencias for r in chaves[ch]):
                    raise ValueError(f"Caminho ambíguo entre {inicio} e {destino}. Especifique o papel da FK.")
            comprovado = False
        colunas = catalogo[destino]["colunas"]
        # COLUMN_KEY permite reconstruir a PK completa, inclusive composta.
        # Inferir unicidade de uma coluna de outro índice exigiria sua definição.
        referidas = {r["destino"].split(".")[1].casefold() for r in chaves[ch]}
        primarias = {c["nome"].casefold() for c in colunas if c.get("chave") == "PRI"}
        if not primarias or not primarias <= referidas:
            comprovado = False
    return plano if comprovado else set()


def _completar_relacoes_por_tabela(propostas: list, chaves: dict) -> list:
    """Trata uma relação escrita só com nomes de tabela ("a" -> "b").

    Com exatamente uma chave estrangeira entre as duas tabelas, completa com
    ela. Com várias ou nenhuma, a proposta não diz qual coluna usar e é
    descartada: o caminho fica a cargo do planejamento por campos e filtros,
    que já recusa caminhos ambíguos. Uma proposta do modelo sozinha nunca
    escolhe entre duas chaves.
    """
    completas = []
    for par in propostas:
        if not isinstance(par, dict) or not all(isinstance(par.get(k), str) for k in ("origem", "destino")):
            raise ValueError("Relacionamento sem origem ou destino qualificado.")
        if "." in par["origem"] and "." in par["destino"]:
            completas.append(par)
            continue
        ta, tb = (par[k].split(".")[0].strip().casefold() for k in ("origem", "destino"))
        opcoes = []
        for componentes in chaves.values():
            a, b = (componentes[0][k].split(".")[0].casefold() for k in ("origem", "destino"))
            if {a, b} == {ta, tb} and a != b:
                opcoes.append(componentes)
        if len(opcoes) == 1:
            completas.extend({"origem": r["origem"], "destino": r["destino"]} for r in opcoes[0])
    return completas


def planejar_relacoes(necessarias: set[str], propostas: list, estrutura: dict, requisicao: dict):
    """Liga campos, filtros e entidade. Uma proposta do LLM sozinha não desfaz empates."""
    chaves = chaves_do_catalogo(estrutura)
    declarados = set()
    propostas = _completar_relacoes_por_tabela(propostas, chaves)
    for par in propostas:
        declarados.add(par_colunas(par["origem"], par["destino"]))
    inexistentes = declarados - set().union(*chaves)
    if inexistentes:
        citados = sorted(
            f"{p['origem']} -> {p['destino']}" for p in propostas
            if par_colunas(p["origem"], p["destino"]) in inexistentes
        )
        raise ValueError(
            "Relacionamento inexistente no esquema: " + "; ".join(dict.fromkeys(citados))
            + ". Use chaves estrangeiras do catálogo no formato tabela.coluna -> tabela.coluna."
        )

    termos = [*requisicao["campos"], *requisicao.get("filtros", {})]
    termos.extend(requisicao.get("agrupamento", []))
    termos.extend(a["campo"] for a in requisicao.get("agregacoes", []))
    referencias = {t.strip().casefold() for t in termos}
    # Guarde os papéis também das tabelas que podem servir de intermediárias.
    descricoes = [_termos(t) for t in termos if "." not in t]
    vizinhos = defaultdict(list)
    extremos = {}
    papeis = defaultdict(dict)
    for chave, componentes in chaves.items():
        primeiro = componentes[0]
        a, b = (primeiro[k].split(".")[0].casefold() for k in ("origem", "destino"))
        extremos[chave] = (a, b)
        vizinhos[a].append((b, chave))
        vizinhos[b].append((a, chave))
        if a == b:
            continue
        explicita = False
        pistas = set()
        for relacao in componentes:
            origem = relacao["origem"].casefold()
            coluna = origem.split(".")[1]
            papel = coluna.removesuffix("_id").removeprefix("id_")
            if origem in referencias:
                explicita = True
            if papel != coluna:
                pistas.update(_ocorrencias_papel(descricoes, papel))
        papeis[frozenset((a, b))][chave] = (explicita, pistas)

    permitidas = set()
    for opcoes in papeis.values():
        indicadas = _papeis_indicados(opcoes)
        if len(indicadas) == 1 and set(extremos[next(iter(indicadas))]) <= necessarias:
            permitidas.update(indicadas)

    # Dentro das tabelas efetivamente pedidas, uma cadeia de FKs com papéis
    # coerentes pode estar completa mesmo se outra rota sair desse conjunto.
    internas = {ch for ch, (a, b) in extremos.items() if {a, b} <= necessarias}
    for ch in internas - permitidas:
        a, b = extremos[ch]
        if a == b or _caminho(vizinhos, a, b, permitidas=internas, ignorar=ch) is not None:
            continue
        # Exija uma terceira âncora na componente e o papel da tabela destino
        # na chave de origem. Proximidade por si só não identifica um papel.
        terceira_ancora = any(t not in (a, b) and t in necessarias
                              for ponta in (a, b) for t, _ in vizinhos[ponta])
        if terceira_ancora and _papel_neutro(chaves[ch], b):
            permitidas.add(ch)

    principais = tabelas_mencionadas(requisicao["entidade"], necessarias, entidade=True)
    inicio = next(iter(principais)) if len(principais) == 1 else min(necessarias)
    destinos = sorted(necessarias - {inicio})
    candidatas = set()
    for fim in destinos:
        caminho = _caminho(vizinhos, inicio, fim)
        if caminho is None:
            raise ValueError(f"Sem caminho de chaves estrangeiras entre {inicio} e {fim}.")
        candidatas.update(caminho)
    # Toda ligação obrigatória está em qualquer caminho entre os extremos.
    # Remover essa FK desconecta suas tabelas. Uma FK composta é uma única aresta.
    for chave in candidatas - permitidas:
        a, b = extremos[chave]
        if _caminho(vizinhos, a, b, ignorar=chave) is None:
            permitidas.add(chave)

    if destinos and len(principais) == 1 and (requisicao.get("agregacoes") or any(
        _caminho(vizinhos, inicio, fim, permitidas=permitidas) is None for fim in destinos
    )):
        permitidas.update(_plano_com_intermediarias(
            inicio, necessarias, extremos, chaves, papeis, permitidas, requisicao, estrutura, referencias
        ))

    usadas = set()
    for fim in destinos:
        caminho = _caminho(vizinhos, inicio, fim, permitidas=permitidas)
        if caminho is None or any(
            _caminho(vizinhos, inicio, fim, permitidas=permitidas, ignorar=ch) is not None
            for ch in caminho
        ):
            raise ValueError(f"Caminho ambíguo entre {inicio} e {fim}. Especifique o papel ou a coluna da FK.")
        usadas.update(caminho)
    sobrando = declarados - set().union(*usadas)
    if sobrando:
        # Cite só nomes do catálogo (nunca valores), para que a nova tentativa
        # saiba qual relação retirar e qual caminho os campos e filtros exigem.
        extras = sorted(
            f"{p['origem']} -> {p['destino']}" for p in propostas
            if par_colunas(p["origem"], p["destino"]) in sobrando
        )
        esperado = sorted(
            f"{r['origem']} -> {r['destino']}" for ch in usadas for r in chaves[ch]
        )
        raise ValueError(
            "JOIN adicional ou divergente do caminho solicitado. "
            f"Relação fora do caminho planejado: {'; '.join(dict.fromkeys(extras))}. "
            "Com as colunas de campos e filtros desta resposta, o caminho seria: "
            f"{'; '.join(esperado) or 'nenhuma relação'}. Confira antes se cada filtro "
            "está na coluna certa."
        )
    for chave in usadas:
        if chave & declarados and not chave <= declarados:
            raise ValueError("Chave estrangeira composta incompleta na interpretação.")

    tabelas = necessarias.union(*(extremos[ch] for ch in usadas))
    return (
        [t for t in estrutura["tabelas"] if t.casefold() in tabelas],
        [{k: r[k] for k in ("origem", "destino")}
         for ch, componentes in chaves.items() if ch in usadas for r in componentes],
    )
