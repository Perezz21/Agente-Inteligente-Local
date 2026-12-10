"""Preenche o resultado esperado dos cenários a partir de consultas de referência.

Cada cenário pode ter um bloco "referencia", escrito à mão por quem conhece o
banco, independente do agente:

    "referencia": {
        "consulta": "SELECT rios.nome AS nome FROM rios WHERE rios.nome = %s",
        "parametros": ["Rio Claro"],
        "colunas": {"rios.nome": "nome"}
    }

O script executa a consulta no banco configurado no .env, pela mesma conta de
leitura do agente, e grava "resultado_esperado" e "colunas_referencia" no
cenário. Nenhuma chamada ao modelo é feita.

Uso:
    python -m src.gerar_referencias --arquivo experiments/cenarios_sakila.json
    python -m src.gerar_referencias --arquivo ... --sobrescrever

Revise o arquivo gerado (git diff) antes de usá-lo como gabarito.
"""

import argparse
import json
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from src.agente.database import DatabaseClient


def valor_para_json(valor: Any) -> Any:
    """Converte valores do conector para o formato usado nos gabaritos."""
    if valor is None or isinstance(valor, (bool, int, float, str)):
        return valor
    if isinstance(valor, Decimal):
        return str(valor)
    if isinstance(valor, (date, datetime, time)):
        return valor.isoformat()
    if isinstance(valor, timedelta):
        return str(valor)
    raise ValueError(f"Tipo de valor não suportado no gabarito: {type(valor).__name__}.")


def validar_referencia(cenario: dict) -> dict | None:
    """Confere o bloco "referencia" de um cenário, quando existir."""
    referencia = cenario.get("referencia")
    if referencia is None:
        return None
    identificador = cenario.get("id", "?")
    if not isinstance(referencia, dict):
        raise ValueError(f"{identificador}: referencia deve ser um objeto.")
    consulta = referencia.get("consulta")
    parametros = referencia.get("parametros", [])
    colunas = referencia.get("colunas")
    if not isinstance(consulta, str) or not consulta.strip():
        raise ValueError(f"{identificador}: referencia.consulta vazia.")
    if not isinstance(parametros, list) or consulta.count("%s") != len(parametros):
        raise ValueError(f"{identificador}: parâmetros não batem com os marcadores %s.")
    if (
        not isinstance(colunas, dict) or not colunas
        or not all(isinstance(k, str) and k and isinstance(v, str) and v
                   for k, v in colunas.items())
        or len(set(colunas.values())) != len(colunas)
    ):
        raise ValueError(f"{identificador}: referencia.colunas inválidas.")
    return {"consulta": consulta, "parametros": parametros, "colunas": colunas}


def preencher_cenarios(cenarios: list[dict], banco, sobrescrever: bool = False) -> dict:
    """Executa as referências e grava o gabarito em cada cenário."""
    resumo = {"preenchidos": 0, "mantidos": 0, "sem_referencia": 0, "vazios": []}
    for cenario in cenarios:
        referencia = validar_referencia(cenario)
        if referencia is None:
            resumo["sem_referencia"] += 1
            continue
        if "resultado_esperado" in cenario and not sobrescrever:
            resumo["mantidos"] += 1
            continue
        registros = banco.execute_select(referencia["consulta"], referencia["parametros"])
        esperadas = set(referencia["colunas"].values())
        linhas = []
        for linha in registros:
            if set(linha) != esperadas:
                raise ValueError(
                    f"{cenario['id']}: colunas retornadas {sorted(linha)} "
                    f"diferem de referencia.colunas {sorted(esperadas)}."
                )
            linhas.append({chave: valor_para_json(v) for chave, v in linha.items()})
        cenario["resultado_esperado"] = linhas
        cenario["colunas_referencia"] = dict(referencia["colunas"])
        cenario.setdefault("ordem_importa", False)
        resumo["preenchidos"] += 1
        if not linhas:
            resumo["vazios"].append(cenario["id"])
    return resumo


def main() -> None:
    parser = argparse.ArgumentParser(description="Gerar gabaritos dos cenários.")
    parser.add_argument("--arquivo", required=True, type=Path)
    parser.add_argument("--sobrescrever", action="store_true",
                        help="Refazer gabaritos que já existem no arquivo.")
    args = parser.parse_args()

    cenarios = json.loads(args.arquivo.read_text(encoding="utf-8"))
    if not isinstance(cenarios, list):
        raise SystemExit("O arquivo deve conter uma lista de cenários.")
    for cenario in cenarios:
        validar_referencia(cenario)

    banco = DatabaseClient()
    try:
        banco.connect()
        resumo = preencher_cenarios(cenarios, banco, args.sobrescrever)
    finally:
        banco.close()

    args.arquivo.write_text(
        json.dumps(cenarios, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        f"Gabaritos preenchidos: {resumo['preenchidos']}; "
        f"mantidos: {resumo['mantidos']}; sem referência: {resumo['sem_referencia']}."
    )
    if resumo["vazios"]:
        print(
            "Atenção: a consulta de referência não retornou linhas em "
            f"{', '.join(resumo['vazios'])}. Confira se o valor do filtro existe no banco."
        )
    print("Revise o arquivo antes de usá-lo como gabarito.")


if __name__ == "__main__":
    main()
