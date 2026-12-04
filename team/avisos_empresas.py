# -*- coding: utf-8 -*-
"""Aviso de prazo às empresas — e-mail automático para os contatos de cada uma.

Duas mensagens, ambas só em dia útil:
  • "data"  — no 1º dia útil do mês: avisa QUANDO o fechamento vence;
  • "vence" — no próprio dia do prazo daquela empresa.

O prazo é o do SEGMENTO da empresa (Administração › Organização › Segmentos):
Holdinhas no 2º dia útil, Investimentos no 8º, o resto no 5º. Empresa sem
segmento usa o padrão (5º). O e-mail de atraso ficou de fora de propósito:
depende de amarrar a atividade do cronograma.
"""
import fuso
from datetime import datetime

from models import db, Company, get_setting, current_competency
from team.models_workflow import (CompanyNoticeLog, Segment,
                                  AVISO_ASSUNTO_DATA, AVISO_CORPO_DATA,
                                  AVISO_ASSUNTO_VENCE, AVISO_CORPO_VENCE,
                                  AVISO_ASSUNTO_LEMBRETE, AVISO_CORPO_LEMBRETE)
from team.models import CompanyAssignment

PADRAO = {
    "aviso_emp_ativo": "1",
    "aviso_emp_assunto_data": AVISO_ASSUNTO_DATA,
    "aviso_emp_corpo_data": AVISO_CORPO_DATA,
    "aviso_emp_assunto_vence": AVISO_ASSUNTO_VENCE,
    "aviso_emp_corpo_vence": AVISO_CORPO_VENCE,
    "aviso_emp_assunto_lembrete": AVISO_ASSUNTO_LEMBRETE,
    "aviso_emp_corpo_lembrete": AVISO_CORPO_LEMBRETE,
}
MESES = ["", "janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho",
         "agosto", "setembro", "outubro", "novembro", "dezembro"]


_CORPO_DATA_ANTIGOS = [
    """Olá, {empresa}.

O fechamento de {competencia} deve ser enviado à Controladoria J&F até
{prazo} ({du}º dia útil de {mes_envio}).

Qualquer dúvida, é só responder este e-mail.

Controladoria J&F""",
    """Olá, {empresa}.

O fechamento de {competencia} deve ser enviado à Controladoria J&F até
{prazo} ({du}º dia útil de {mes_envio}).

Qualquer dúvida, é só responder este e-mail. Se preferir conversar,
agende um horário: {agendar}

Controladoria J&F""",
    """Olá, {empresa}.

O fechamento de {competencia} deve ser enviado à Controladoria J&F até
{prazo} ({du}º dia útil de {mes_envio}).

Qualquer dúvida, é só responder este e-mail.
Se preferir conversar, agende um horário: {agendar}

Controladoria J&F""",
]


def _norm(t):
    return "\n".join(l.rstrip() for l in (t or "").replace("\r\n", "\n").strip().split("\n"))


def config(chave):
    v = get_setting(chave)
    if chave == "aviso_emp_corpo_data" and v and _norm(v) in {_norm(x) for x in _CORPO_DATA_ANTIGOS}:
        v = None                     # ainda é um texto antigo de fábrica: vale o novo (com o convite da reunião)
    return v if v not in (None, "") else PADRAO.get(chave, "")


def ligado():
    return str(config("aviso_emp_ativo")) == "1"


def _mes_seguinte(comp):
    return (comp.year + 1, 1) if comp.month == 12 else (comp.year, comp.month + 1)


def prazo_da_empresa(company_id, comp, prazos_seg=None, assigns=None):
    """(data, nº do dia útil) do prazo daquela empresa na competência."""
    from engine.calendar_br import business_days
    if not comp:
        return None, None
    if prazos_seg is None:
        prazos_seg = {s.name: (s.prazo_du or 5) for s in Segment.query.all()}
    if assigns is None:
        assigns = {a.company_id: a for a in CompanyAssignment.query.all()}
    a = assigns.get(company_id)
    du = prazos_seg.get(a.segment if a else None, 5) or 5
    dias = business_days(*_mes_seguinte(comp))
    if not dias:
        return None, du
    return dias[min(du, len(dias)) - 1], du


def empresas_do_aviso():
    """Empresas ativas marcadas para receber, com pelo menos um contato ativo."""
    out = []
    for c in Company.query.filter_by(active=True, avisar_prazo=True).order_by(Company.name):
        emails = [x.email for x in c.contatos if x.active and x.email]
        if emails:
            out.append((c, emails))
    return out


_DIAS_EXT = ["segunda-feira", "terça-feira", "quarta-feira", "quinta-feira", "sexta-feira", "sábado", "domingo"]
_CLIQUE = "\x00CLIQUE\x00"


def _dados(empresa, comp, prazo, du, agendar=None):
    dados = {"empresa": empresa.name, "competencia": comp.label if comp else "",
             "prazo": prazo.strftime("%d/%m/%Y") if prazo else "",
             "du": du or "", "mes_envio": MESES[prazo.month] if prazo else "",
             "hoje": fuso.hoje().strftime("%d/%m/%Y"), "dia_reuniao": "", "agendar": ""}
    try:
        from team import agenda
        ds = agenda.dias_reuniao(empresa.id, comp)
        if ds:
            dados["dia_reuniao"] = " ou ".join(f"{_DIAS_EXT[d.weekday()]}, {d.strftime('%d/%m/%Y')}" for d in ds)
        dados["agendar"] = agendar if agendar is not None else agenda.url_para_empresa(empresa.id)
        if agendar is None and agenda.reuniao_do_ciclo(empresa.id, comp):
            dados["agendar"] = dados["dia_reuniao"] = ""      # já tem reunião (inclusive marcada por nós): não cobra agendamento
    except Exception:
        if agendar is not None:
            dados["agendar"] = agendar
    return dados


def _texto(chave, empresa, comp, prazo, du, agendar=None, html=False):
    """Texto do aviso. `{clique_aqui}` vira link (HTML) ou 'Clique aqui (URL)' (texto puro);
    sem agendamento, somem as linhas do convite da reunião."""
    dados = _dados(empresa, comp, prazo, du, agendar)
    url = dados["agendar"]
    base = config(chave)
    if not url:
        base = "\n".join(l for l in base.split("\n")
                         if not any(m in l for m in ("{agendar}", "{clique_aqui}", "{dia_reuniao}")))
    dados["clique_aqui"] = _CLIQUE
    try:
        txt = base.format(**dados)
    except (KeyError, IndexError, ValueError):
        txt = base          # marcador digitado errado não derruba o envio
    if html:
        from html import escape
        corpo = escape(txt).replace("\n", "<br>\n")
        ancora = f'<a href="{escape(url)}" style="color:#1F4E79;font-weight:bold;">Clique aqui</a>' if url else "Clique aqui"
        return (f'<div style="font-family:Segoe UI,Arial,sans-serif;font-size:14px;color:#1b2a3a;line-height:1.5;">'
                + corpo.replace(_CLIQUE, ancora) + "</div>")
    return txt.replace(_CLIQUE, f"Clique aqui ({url})" if url else "Clique aqui")


def montar_aviso(kind, empresa, comp, prazo, du, agendar=None):
    """(assunto, texto, html) do aviso `kind` ('data'|'vence')."""
    return (_texto(f"aviso_emp_assunto_{kind}", empresa, comp, prazo, du, agendar),
            _texto(f"aviso_emp_corpo_{kind}", empresa, comp, prazo, du, agendar),
            _texto(f"aviso_emp_corpo_{kind}", empresa, comp, prazo, du, agendar, html=True))


def _ja_enviado(company_id, comp_id, kind):
    return (CompanyNoticeLog.query
            .filter_by(company_id=company_id, competency_id=comp_id, kind=kind)
            .filter(CompanyNoticeLog.status != "falhou").count() > 0)


def envia(kind, empresa, emails, comp, prazo, du, quem=None, dry_run=False, ref=None):
    """Manda um aviso e registra. Retorna (ok, detalhe)."""
    from team import alerts
    assunto, corpo, corpo_html = montar_aviso(kind, empresa, comp, prazo, du)
    if dry_run:
        return True, "simulado"
    ok, err = alerts.send_email(", ".join(emails), assunto, corpo, html=corpo_html)
    log = CompanyNoticeLog(
        company_id=empresa.id, competency_id=(comp.id if comp else None), kind=kind,
        to_addr=", ".join(emails)[:400], subject=assunto[:240],
        status=("enviado" if ok else ("simulado" if err == "email_desligado" else "falhou")),
        detail=((err or "") + (f" ref={ref.isoformat()}" if ref else ""))[:300], sent_at=datetime.utcnow(), sent_by=quem)
    db.session.add(log)
    db.session.commit()
    return ok, (err or "")


def reenvia_link(empresa, quem=None):
    """Reenvia à empresa o e-mail com o link de agendamento (mesmo texto do lembrete).
    Retorna (ok, mensagem). Vale para todos os contatos ativos da empresa."""
    from team import agenda
    comp = current_competency()
    emails = [x.email for x in empresa.contatos if x.active and x.email]
    if not emails:
        return False, "A empresa não tem responsável com e-mail cadastrado (Admin › Entidades › Detalhes)."
    if not agenda.url_para_empresa(empresa.id):
        return False, "O link da empresa está desativado ou o agendamento está desligado."
    prazo, du = prazo_da_empresa(empresa.id, comp)
    ok, det = envia("lembrete", empresa, emails, comp, prazo, du, quem=quem, ref=fuso.hoje())
    return ok, (", ".join(emails) if ok else (det or "falha no envio"))


COPIA_CONTROLADORIA = "controladoria@jfsa.com.br"
ANEXO_ASSUNTO = "Controladoria J&F — {empresa}"
ANEXO_CORPO = """Olá, {empresa}.

Segue em anexo o documento da Controladoria J&F.

Qualquer dúvida, é só responder este e-mail.

Controladoria J&F"""
EXT_ANEXO = {".pdf", ".xlsx", ".xlsm", ".xls", ".csv", ".docx", ".doc", ".pptx", ".ppt",
             ".png", ".jpg", ".jpeg", ".zip", ".txt"}
MAX_ANEXO = 20 * 1024 * 1024        # soma de todos os anexos de um e-mail
MAX_ARQUIVOS = 10


def anexo_padrao():
    """Texto padrão do e-mail avulso com anexo (o que a pessoa escolheu guardar)."""
    return (get_setting("anexo_emp_assunto") or ANEXO_ASSUNTO, get_setting("anexo_emp_corpo") or ANEXO_CORPO)


def _marcadores(txt, empresa):
    comp = current_competency()
    dados = {"empresa": empresa.name, "competencia": comp.label if comp else "",
             "hoje": fuso.hoje().strftime("%d/%m/%Y"), "prazo": "", "du": "", "mes_envio": ""}
    try:
        return txt.format(**dados)
    except (KeyError, IndexError, ValueError):
        return txt                      # marcador digitado errado não derruba o envio


def envia_com_anexo(empresa, assunto, corpo, arquivos, quem=None):
    """E-mail avulso a uma empresa, com um ou mais anexos [(nome, bytes)], sempre com cópia para a Controladoria.
    Vai para todos os contatos ativos da empresa. Retorna (ok, detalhe)."""
    import mimetypes
    from html import escape
    from team import alerts
    emails = [x.email for x in empresa.contatos if x.active and x.email]
    if not emails:
        return False, "A empresa não tem responsável com e-mail cadastrado."
    assunto = _marcadores(assunto, empresa)
    corpo = _marcadores(corpo, empresa)
    html = ('<div style="font-family:Segoe UI,Arial,sans-serif;font-size:14px;color:#1b2a3a;line-height:1.5;">'
            + escape(corpo).replace("\n", "<br>\n") + "</div>")
    anexos = [(n, d, mimetypes.guess_type(n)[0] or "application/octet-stream") for n, d in arquivos]
    nomes = ", ".join(n for n, _ in arquivos)
    ok, err = alerts.send_email(", ".join(emails), assunto, corpo, lista=True, html=html,
                                anexos=anexos, cc=COPIA_CONTROLADORIA)
    comp = current_competency()
    db.session.add(CompanyNoticeLog(
        company_id=empresa.id, competency_id=(comp.id if comp else None), kind="anexo",
        to_addr=(", ".join(emails) + " | cc " + COPIA_CONTROLADORIA)[:400], subject=assunto[:240],
        status=("enviado" if ok else ("simulado" if err == "email_desligado" else "falhou")),
        detail=((err or "") + f" anexo={nomes}")[:300], sent_at=datetime.utcnow(), sent_by=quem))
    db.session.commit()
    return ok, (err or "")


def emails_de_controle():
    """Para quem vai o protocolo de envio: a lista "Protocolo" (Comunicação).
    O administrador não recebe por ser administrador."""
    from team import comunicacao
    return comunicacao.emails_da_lista("protocolo")


def avisa_controle(ref, comp, enviados, falhas, dry_run=False):
    """Manda ao administrador o comprovante do que foi disparado às empresas."""
    from team import alerts
    if falhas and not dry_run:
        from team import comunicacao
        comunicacao.avisa_sistema("avisos_empresas", f"{len(falhas)} aviso(s) de prazo às empresas falharam",
                                  "\n".join(f"{e}: {d}" for e, d in falhas[:30]))
    if not enviados and not falhas:
        return False
    destinos = emails_de_controle()
    if not destinos or dry_run:
        return False
    linhas = [f"Avisos de prazo enviados em {ref.strftime('%d/%m/%Y')}"
              + (f" — fechamento {comp.label}" if comp else ""), ""]
    for kind, empresa, emails, prazo in enviados:
        rot = {"data": "aviso da data", "lembrete": "lembrete de agendamento"}.get(kind, "vence hoje")
        linhas.append(f"  • {empresa} — {rot} — para {', '.join(emails)}"
                      + (f" — prazo {prazo.strftime('%d/%m/%Y')}" if prazo else ""))
    if falhas:
        linhas += ["", "Falhas:"] + [f"  • {e} — {d}" for e, d in falhas]
    linhas += ["", f"Total: {len(enviados)} enviado(s)"
               + (f", {len(falhas)} falha(s)." if falhas else ".")]
    corpo = "\n".join(linhas)
    assunto = (f"[Controle] {len(enviados)} aviso(s) de prazo enviado(s) às empresas"
               + (f" — {comp.label}" if comp else ""))
    ok, _err = alerts.send_email(", ".join(destinos), assunto, corpo, lista=True)
    return ok


def rodar(ref=None, quem=None, forcar=None, dry_run=False):
    """Roda os avisos do dia. `forcar` ('data'|'vence') ignora a regra de data.

    Idempotente: cada empresa recebe uma vez por competência e por tipo.
    """
    ref = ref or fuso.hoje()
    resumo = {"data": 0, "vence": 0, "lembrete": 0, "falhas": 0, "pulado": None}
    if not ligado() and not forcar:
        resumo["pulado"] = "avisos desligados"
        return resumo
    if not fuso.pode_avisar(ref) and not forcar:
        resumo["pulado"] = "dia não útil"
        return resumo
    comp = current_competency()
    if not comp:
        resumo["pulado"] = "sem competência"
        return resumo
    from engine.calendar_br import business_days
    dias_mes = business_days(ref.year, ref.month)
    primeiro_du = dias_mes[0] if dias_mes else None
    prazos_seg = {s.name: (s.prazo_du or 5) for s in Segment.query.all()}
    assigns = {a.company_id: a for a in CompanyAssignment.query.all()}

    enviados, falhas = [], []
    for empresa, emails in empresas_do_aviso():
        prazo, du = prazo_da_empresa(empresa.id, comp, prazos_seg, assigns)
        for kind, quando in (("data", primeiro_du), ("vence", prazo)):
            if forcar and forcar != kind:
                continue
            if not forcar and (quando is None or ref != quando):
                continue
            if not forcar and _ja_enviado(empresa.id, comp.id, kind):
                continue
            ok, det = envia(kind, empresa, emails, comp, prazo, du,
                            quem=quem, dry_run=dry_run)
            resumo[kind] += 1 if ok else 0
            resumo["falhas"] += 0 if ok else 1
            (enviados if ok else falhas).append(
                (kind, empresa.name, emails, prazo) if ok else (empresa.name, det))
    # lembrete DIÁRIO de agendamento: do dia seguinte ao aviso do 1º dia útil até o prazo de
    # entrega, enquanto a empresa não tiver reunião marcada
    if not forcar or forcar == "lembrete":
        from team import agenda
        if agenda.ativo():
            dias_ciclo = business_days(*_mes_seguinte(comp))
            ini_ciclo = dias_ciclo[0] if dias_ciclo else None
            for empresa, emails in empresas_do_aviso():
                prazo, du = prazo_da_empresa(empresa.id, comp, prazos_seg, assigns)
                if not prazo or not ini_ciclo:
                    continue
                if not forcar and not (ini_ciclo < ref <= prazo):
                    continue
                if agenda.reuniao_do_ciclo(empresa.id, comp):
                    continue                                  # já agendou
                if not forcar and _lembrete_hoje(empresa.id, ref):
                    continue
                if not agenda.url_para_empresa(empresa.id):
                    continue                                  # link desativado
                mem = agenda.membro_da_empresa(empresa.id)
                if not agenda.horarios_livres(mem.id if mem else None, empresa.id):
                    continue                                  # sem horário livre: lembrar não ajuda
                ok, det = envia("lembrete", empresa, emails, comp, prazo, du,
                                quem=quem, dry_run=dry_run, ref=ref)
                resumo["lembrete"] += 1 if ok else 0
                resumo["falhas"] += 0 if ok else 1
                (enviados if ok else falhas).append(
                    ("lembrete", empresa.name, emails, prazo) if ok else (empresa.name, det))
    resumo["controle"] = avisa_controle(ref, comp, enviados, falhas, dry_run=dry_run)
    return resumo


def _lembrete_hoje(company_id, ref):
    """Já mandou o lembrete de agendamento hoje para esta empresa?"""
    for lg in (CompanyNoticeLog.query.filter_by(company_id=company_id, kind="lembrete")
               .order_by(CompanyNoticeLog.sent_at.desc()).limit(3).all()):
        if lg.status != "falhou" and f"ref={ref.isoformat()}" in (lg.detail or ""):
            return True
    return False
