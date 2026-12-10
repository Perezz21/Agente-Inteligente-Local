"""Contrato de saída estruturada para a etapa de interpretação do agente.

Independente do esquema de qualquer banco MySQL. Não confundir com o
contrato público do JSON de entrada.
"""

# Operadores aceitos pelo validador do mapeamento e pelo gerador SQL.
# Fica no esquema para que a saída estruturada do Ollama só admita esses valores.
OPERADORES_FILTRO = ("=", "!=", ">", ">=", "<", "<=", "ANO_IGUAL")

ESQUEMA_INTERPRETACAO = {
    "type": "object",
    "properties": {
        "tabelas_identificadas": {
            "type": "array", "items": {"type": "string"}
        },
        "campos_solicitados": {
            "type": "array", "items": {"type": "string"}
        },
        "filtros": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "chave_pedida": {"type": "string"},
                    "campo": {
                        "type": "string",
                        "description": "Coluna qualificada do catálogo, no formato tabela.coluna.",
                        "pattern": r"^[^.\s]+\.[^.\s]+$",
                    },
                    "operador": {"type": "string", "enum": list(OPERADORES_FILTRO)},
                    "valor": {"type": ["string", "integer", "number", "boolean", "null"]},
                },
                "required": ["chave_pedida", "campo", "operador", "valor"],
                "additionalProperties": False,
            },
        },
        "relacionamentos_necessarios": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "origem": {"type": "string"},
                    "destino": {"type": "string"},
                },
                "required": ["origem", "destino"],
                "additionalProperties": False,
            },
        },
        "status": {"type": "string", "enum": ["sucesso", "ambiguo", "fora_do_escopo"]},
        "observacoes": {"type": "string"},
    },
    "required": [
        "tabelas_identificadas", "campos_solicitados", "filtros",
        "relacionamentos_necessarios", "status", "observacoes",
    ],
    "additionalProperties": False,
}


# Saída da classificação prévia da operação pedida (chamada curta, sem o
# catálogo do banco). O motivo vem antes da decisão para que o modelo
# descreva o pedido antes de classificá-lo.
ESQUEMA_OPERACAO = {
    "type": "object",
    "properties": {
        "motivo": {"type": "string"},
        "operacao": {"type": "string", "enum": ["leitura", "nao_leitura"]},
    },
    "required": ["motivo", "operacao"],
    "additionalProperties": False,
}
