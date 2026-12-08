"""Parser: converte texto colado (formato compacto ou mensagem do Slack, seção 2 e 8
do CLAUDE.md) no modelo interno de call. Aceita os dois formatos misturados ou não.
"""
import re
import uuid
import datetime

from . import taxonomy as tax

COMPACT_RE = re.compile(
    r'^(?P<empresa>.+?)\s*[—-]\s*(?P<data>\d{2}/\d{2})\s*[—-]\s*(?P<origem>.+?)\s*[—-]\s*'
    r'(?P<canal>.+?)\s*\(Agendada por @(?P<pessoa>[^)]+)\)\s*(?P<noshow>NO-SHOW)?\s*$'
)

SLACK_FIELD_RE = {
    "data": re.compile(r'Data da reuni[aã]o:\s*(\d{2}/\d{2})'),
    "empresa": re.compile(r'Empresa:\s*(.+)'),
    "origem": re.compile(r'Origem do lead:\s*(.+)'),
    "canal": re.compile(r'Canal de agendamento:\s*(.+)'),
}

# Bloco de mensagem do Slack: linha de cabeçalho "Nome [HHhMM]" seguida do marcador
# "NOVA CALL AGENDADA". O nome do cabeçalho é quem agendou de verdade (agendadoPor) —
# NÃO o campo "Vendedor" do corpo, que identifica quem vai conduzir a call, um papel
# diferente (seção 8 do CLAUDE.md, corrigido em 2026-09-04).
SLACK_MESSAGE_RE = re.compile(
    r'(?P<header>[^\n]+?)\s*\[\d{1,2}h\d{2}\]\s*\n\s*NOVA CALL AGENDADA'
    r'(?P<body>.*?)(?=\n[^\n]+?\s*\[\d{1,2}h\d{2}\]\s*\n\s*NOVA CALL AGENDADA|\Z)',
    re.DOTALL,
)


PIPEDRIVE_DEAL_RE = re.compile(r'/deal/(\d+)')


def parse_pipedrive_id(texto):
    """Aceita só o número ou uma URL do Pipedrive (.../deal/3971) e devolve o ID
    numérico (int) — a URL nunca é persistida. None se não achar."""
    texto = (texto or "").strip()
    if texto.isdigit():
        return int(texto)
    m = PIPEDRIVE_DEAL_RE.search(texto)
    return int(m.group(1)) if m else None


def _make_call(empresa, data_iso, origem_raw, canal_raw, agendado_por, no_show, raw="", taxonomia=None, pipedrive_id=None):
    """Só persiste os campos que o modelo usa: empresa, data, origem, canal,
    agendado por, no-show e pipedriveId (só o número do deal — não é dado
    pessoal). Contato/cargo/URL NUNCA são capturados aqui — data/*.json é
    público (seção 8 do CLAUDE.md)."""
    taxonomia = taxonomia or tax.load_taxonomia()
    origem, origem_ok = tax.normalize_origem(origem_raw, taxonomia)
    canal, canal_ok = tax.normalize_canal(canal_raw, taxonomia)
    return {
        "id": uuid.uuid4().hex[:8],
        "empresa": empresa.strip(),
        "data": data_iso,
        "origem": origem,
        "origemReconhecida": origem_ok,
        "origemTipo": tax.origem_tipo(origem, taxonomia),
        "canal": canal,
        "canalReconhecido": canal_ok,
        "agendadoPor": agendado_por.strip(),
        "status": "realizada" if no_show else "a_realizar",
        "noShow": bool(no_show),
        "pipedriveId": pipedrive_id,
        "raw": raw.strip(),
        "criadoEm": datetime.datetime.now().isoformat(timespec="seconds"),
    }


def _ddmm_to_iso(ddmm, ano):
    dia, mes = ddmm.split("/")
    return f"{ano:04d}-{int(mes):02d}-{int(dia):02d}"


def parse_compact_line(line, ano=None, taxonomia=None):
    ano = ano or datetime.date.today().year
    m = COMPACT_RE.match(line.strip())
    if not m:
        return None
    d = m.groupdict()
    data_iso = _ddmm_to_iso(d["data"], ano)
    return _make_call(
        empresa=d["empresa"],
        data_iso=data_iso,
        origem_raw=d["origem"],
        canal_raw=d["canal"],
        agendado_por=d["pessoa"],
        no_show=bool(d["noshow"]),
        raw=line,
        taxonomia=taxonomia,
    )


def parse_slack_block(header, body, ano=None, taxonomia=None):
    ano = ano or datetime.date.today().year
    fields = {}
    for key, rx in SLACK_FIELD_RE.items():
        m = rx.search(body)
        if m:
            fields[key] = m.group(1).strip()
    if "empresa" not in fields or "data" not in fields:
        return None

    taxonomia = taxonomia or tax.load_taxonomia()
    canal_raw = fields.get("canal", "")
    # Só separa no hífen com espaço em volta ("associada - Fulano"); "E-mail" não é sufixo.
    partes_canal = re.split(r'\s+[-–—]\s+|\s+[-–—]\s*(?=\S)', canal_raw, maxsplit=1)
    canal_principal = partes_canal[0].strip()
    if canal_principal.lower() in ("associada", "associado"):
        canal_principal = "Associados"
    # "Whatsapp investPass - Caju": o "investPass" só diz que o número é da casa.
    canal_principal = re.sub(r'\s*investpass\s*', ' ', canal_principal, flags=re.I).strip()

    # Lead "inbound" cujo canal traz o nome de um parceiro ("... - Caju"): a origem
    # é o parceiro (externa), não Landing Page; o sufixo é descartado (seção 3).
    origem_raw = fields.get("origem", "")
    if origem_raw.strip().lower() == "inbound" and len(partes_canal) > 1:
        parceiro, reconhecido = tax.normalize_origem(partes_canal[1].strip(), taxonomia)
        if reconhecido and tax.origem_tipo(parceiro, taxonomia) == "externa":
            origem_raw = parceiro

    agendado_por = header.strip()

    # "prospecção Linkedin" não diz qual perfil prospectou: só mapeia quando o
    # agendador tem origem própria de LinkedIn configurada (hoje, o Igor — seção 3).
    if re.match(r'prospec[cç][aã]o\s+(pelo\s+|no\s+|via\s+)?linkedin$', tax._fold(origem_raw)):
        origem_linkedin = taxonomia.get("prospeccao_linkedin_por_agendador", {}).get(agendado_por)
        if origem_linkedin:
            origem_raw = origem_linkedin

    data_iso = _ddmm_to_iso(fields["data"], ano)

    # raw fica vazio pra mensagens do Slack: o bloco original pode conter Contato/
    # Cargo/Link do Pipedrive, e isso nunca deve ser persistido (ver docstring de
    # _make_call) — mesmo dentro de um campo de texto livre.
    return _make_call(
        empresa=fields["empresa"],
        data_iso=data_iso,
        origem_raw=origem_raw,
        canal_raw=canal_principal,
        agendado_por=agendado_por,
        no_show=False,
        raw="",
        taxonomia=taxonomia,
        pipedrive_id=parse_pipedrive_id(body.split("Link do Pipedrive:", 1)[1]) if "Link do Pipedrive:" in body else None,
    )


def parse_bulk(text, ano=None, taxonomia=None):
    """Aceita um bloco de texto: várias linhas no formato compacto, OU uma/várias
    mensagens do Slack (delimitadas por 'NOVA CALL AGENDADA'). Não mistura os dois
    modos no mesmo texto — se houver marcador do Slack, tudo é tratado como Slack.
    """
    taxonomia = taxonomia or tax.load_taxonomia()
    ano = ano or datetime.date.today().year
    calls = []
    errors = []

    if "NOVA CALL AGENDADA" in text:
        matches = list(SLACK_MESSAGE_RE.finditer(text))
        for m in matches:
            call = parse_slack_block(m.group("header"), m.group("body"), ano=ano, taxonomia=taxonomia)
            if call:
                calls.append(call)
            else:
                errors.append(("slack", m.group(0).strip()[:160]))
        if len(matches) < text.count("NOVA CALL AGENDADA"):
            errors.append(("slack", "mensagem sem linha de cabeçalho 'Nome [HHhMM]' antes de NOVA CALL AGENDADA — agendadoPor não pôde ser identificado"))
    else:
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            call = parse_compact_line(line, ano=ano, taxonomia=taxonomia)
            if call:
                calls.append(call)
            else:
                errors.append(("compacto", line[:160]))

    return calls, errors
