# -*- coding: utf-8 -*-
"""Canais de alerta e ciclo de cobranca do modulo de Gestao do Time.

Politica de sigilo:
- E-mail e Painel (rede interna): podem conter o nome da atividade.
- WhatsApp (Twilio, terceiro): SOMENTE mensagem generica, sem nome de
  atividade/projeto. Ver `_whatsapp_generic`.

Ambos os canais externos sao "guardados": se a dependencia/credencial nao
existir, o envio e registrado como 'simulado' e nada quebra. Isso deixa a
ferramenta plenamente utilizavel na fase de validacao local.
"""
import fuso
import os
from datetime import date, datetime

from models import db, User, Notification, log_audit
from team.models import (Activity, TeamMember, AlertChannelSetting, AlertLog)


# --------------------------------------------------------------------------
# Configuracao (variaveis de ambiente; defaults seguros para validacao local)
# --------------------------------------------------------------------------
def _flag(name, default=False):
    v = os.environ.get(name)
    if v is None:
        return default
    return str(v).strip().lower() in ("1", "true", "yes", "on", "sim")


# SMTP (Gmail com senha de app, ou qualquer provedor): se SMTP_USER existir, o
# canal de e-mail liga sozinho. Sem SMTP, cai no Outlook local (so Windows).
SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD")
SMTP_FROM = os.environ.get("SMTP_FROM") or SMTP_USER

EMAIL_ENABLED = _flag("TEAM_ALERTS_EMAIL", bool(SMTP_USER))
WHATSAPP_ENABLED = _flag("TEAM_ALERTS_WHATSAPP",
                         bool(os.environ.get("TWILIO_ACCOUNT_SID")))
PORTAL_URL = os.environ.get("TEAM_PORTAL_URL", "http://127.0.0.1:5050")


def email_via():
    """Descricao do canal de e-mail em uso (para a tela de Alertas)."""
    return f"SMTP · {SMTP_FROM}" if SMTP_USER else "Outlook local (COM)"


# --------------------------------------------------------------------------
# Canal: E-mail — SMTP (Gmail) com fallback no Outlook COM local
# --------------------------------------------------------------------------
def _sem_administradores(to_addr):
    """Tira do destino quem e administrador: o admin nao recebe e-mail do portal por
    conta propria (o que era dele sai pelas listas de destinatarios)."""
    itens = [e.strip() for e in str(to_addr or "").replace(";", ",").split(",") if e.strip()]
    if not itens:
        return ""
    admins = {(u.email or "").strip().lower()
              for u in User.query.filter_by(role="admin").all() if u.email}
    return ", ".join(e for e in itens if e.lower() not in admins)


def send_email(to_addr, subject, body, lista=False, teste=False, html=None, anexos=None, calendario=None, cc=None):
    """Envia e-mail pelo canal configurado. Retorna (ok, erro) sem lancar.

    `lista=True`: destino vem de uma lista de destinatarios (vale para qualquer
    endereco, inclusive o de um administrador que foi colocado la de proposito);
    `teste=True`: a propria pessoa pediu o teste na tela."""
    if not lista and not teste:
        to_addr = _sem_administradores(to_addr)
        if not to_addr:
            return False, "sem_destinatario"
    if not EMAIL_ENABLED:
        return False, "email_desligado"
    if not to_addr:
        return False, "sem_destinatario"
    extra = {"calendario": calendario} if calendario else {}
    if cc:
        extra["cc"] = cc
    if SMTP_USER:
        return _send_email_smtp(to_addr, subject, body, html, anexos, **extra)
    return send_email_outlook(to_addr, subject, body, html, anexos, **extra)


def _send_email_smtp(to_addr, subject, body, html=None, anexos=None, calendario=None, cc=None):
    import smtplib
    from email.message import EmailMessage
    if not SMTP_PASSWORD:
        return False, "smtp_sem_senha"
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"Controladoria J&F <{SMTP_FROM}>"
    msg["To"] = to_addr
    if cc:
        msg["Cc"] = cc
    msg.set_content(body)
    if html:
        msg.add_alternative(html, subtype="html")
    if calendario:
        # convite EMBUTIDO no corpo (text/calendar; method=REQUEST|CANCEL), como o Outlook/Exchange
        # faz: o Outlook mostra Aceitar/Recusar direto na mensagem, sem abrir arquivo nenhum
        ics_txt, metodo = calendario
        msg.add_alternative(ics_txt, subtype="calendar", params={"method": metodo})
    for nome, dados, mime in (anexos or []):
        tipo, _, resto = mime.partition("/")
        sub_tipo, _, params = resto.partition(";")
        msg.add_attachment(dados, maintype=tipo, subtype=sub_tipo.strip(), filename=nome)
    try:   # pragma: no cover - depende de rede/credencial
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as s:
            s.starttls()
            s.login(SMTP_USER, SMTP_PASSWORD)
            s.send_message(msg)
        return True, None
    except Exception as e:   # pragma: no cover
        return False, f"{type(e).__name__}: {e}"


def send_email_outlook(to_addr, subject, body, html=None, anexos=None, calendario=None, cc=None):
    """Envia e-mail pela instancia local do Outlook (COM) — so em Windows.

    Retorna (ok, error). Se pywin32/Outlook indisponivel, retorna (False, motivo)
    sem lancar excecao.
    """
    if not to_addr:
        return False, "sem_destinatario"
    try:
        import pythoncom  # noqa
        import win32com.client as win32
        pythoncom.CoInitialize()
        try:
            outlook = win32.Dispatch("Outlook.Application")
            mail = outlook.CreateItem(0)  # olMailItem
            mail.To = to_addr
            if cc:
                mail.CC = cc
            mail.Subject = subject
            if html:
                mail.HTMLBody = html
            else:
                mail.Body = body
            import os, tempfile
            tmpdir = tempfile.mkdtemp()
            if calendario:                 # Outlook local: o .ics vai como anexo (único jeito via COM)
                anexos = list(anexos or []) + [("convite.ics", calendario[0].encode("utf-8"), "text/calendar")]
            for nome, dados, _mime in (anexos or []):
                caminho = os.path.join(tmpdir, nome)
                with open(caminho, "wb") as fh:
                    fh.write(dados)
                mail.Attachments.Add(caminho)
            mail.Send()
            return True, None
        finally:
            pythoncom.CoUninitialize()
    except Exception as e:   # pragma: no cover - depende de ambiente Windows/Outlook
        return False, f"{type(e).__name__}: {e}"


# --------------------------------------------------------------------------
# Canal: WhatsApp via Twilio (SOMENTE conteudo generico)
# --------------------------------------------------------------------------
def _whatsapp_generic(n_items):
    """Mensagem generica sem qualquer dado sensivel (nome de atividade/projeto)."""
    if n_items <= 0:
        return None
    plural = "atividade" if n_items == 1 else "atividades"
    return (f"Controladoria J&F: voce tem {n_items} {plural} pendente(s) que "
            f"requerem atencao hoje. Acesse o portal para os detalhes: {PORTAL_URL}")


def send_whatsapp(to_number, generic_message):
    """Envia WhatsApp generico via Twilio. Guardado por flag/credencial.

    Nunca inclua nome de atividade/projeto aqui — o texto ja chega pronto e
    generico de `_whatsapp_generic`.
    """
    if not WHATSAPP_ENABLED:
        return False, "whatsapp_desligado"
    if not to_number or not generic_message:
        return False, "sem_destinatario_ou_msg"
    sid = os.environ.get("TWILIO_ACCOUNT_SID")
    token = os.environ.get("TWILIO_AUTH_TOKEN")
    from_wa = os.environ.get("TWILIO_WHATSAPP_FROM")  # ex.: 'whatsapp:+14155238886'
    if not (sid and token and from_wa):
        return False, "credenciais_twilio_ausentes"
    if not from_wa.startswith("whatsapp:"):
        from_wa = f"whatsapp:{from_wa}"
    to = to_number if to_number.startswith("whatsapp:") else f"whatsapp:{to_number}"
    # API REST do Twilio (mesmo padrao do Release Builder) — sem SDK
    import base64
    import urllib.parse
    import urllib.request
    import urllib.error
    url = f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"
    data = urllib.parse.urlencode(
        {"From": from_wa, "To": to, "Body": generic_message}).encode()
    req = urllib.request.Request(url, data=data, method="POST")
    cred = base64.b64encode(f"{sid}:{token}".encode()).decode()
    req.add_header("Authorization", f"Basic {cred}")
    try:  # pragma: no cover - depende de credencial/externo
        with urllib.request.urlopen(req, timeout=20) as resp:
            return (200 <= resp.status < 300), None
    except urllib.error.HTTPError as e:   # pragma: no cover
        return False, f"twilio_{e.code}: {e.read().decode(errors='ignore')[:200]}"
    except Exception as e:   # pragma: no cover
        return False, f"{type(e).__name__}: {e}"


def normaliza_whatsapp(numero):
    """Deixa o numero em E.164 (+55DDDNUMERO). Aceita '(11) 99999-9999' etc."""
    if not numero:
        return None
    s = str(numero).strip()
    digitos = "".join(ch for ch in s if ch.isdigit())
    if not digitos:
        return None
    if s.startswith("+"):
        return "+" + digitos
    if len(digitos) in (10, 11):          # DDD + numero, sem pais -> Brasil
        return "+55" + digitos
    return "+" + digitos


# --------------------------------------------------------------------------
# Canal: Painel (notificacao interna — reusa Notification do app hospedeiro)
# --------------------------------------------------------------------------
def send_panel(member, title, message, url="/time"):
    """Cria notificacao no portal para o usuario ligado ao membro (se houver).

    Nao faz commit — o ciclo de alertas comita uma unica vez ao final (lote).
    """
    if not member or not member.user_id:
        return False, "membro_sem_login"
    n = Notification(user_id=member.user_id, title=title,
                     message=message, kind="cobranca", url=url)
    n._sem_push = True          # aqui o push e decidido pela coluna Push da matriz
    db.session.add(n)
    return True, None


def _texto_push(body):
    """Corpo curto para a notificacao do aparelho (sem a linha do link)."""
    linhas = [l for l in (body or "").split("\n") if l.strip() and not l.startswith("Abra o portal")]
    return " · ".join(linhas[1:4]) or (linhas[0] if linhas else "")


def send_push(event_key, member, activity, subject, body):
    """Canal push: poe na fila (sai apos o commit do ciclo). Retorna (status, erro)."""
    from team import push as _push
    if not member or not member.user_id:
        return "simulado", "membro_sem_login"
    if not _push.tem_aparelho(member.user_id):
        return "simulado", "sem_aparelho"          # pessoa ainda nao ativou em nenhum aparelho
    url = f"/atividade/{activity.id}" if activity else "/time"
    _push.enfileira(db.session, member.user_id, subject, _texto_push(body), url, event_key)
    return "enviado", None


# --------------------------------------------------------------------------
# Registro / idempotencia
# --------------------------------------------------------------------------
def _already_sent(dedup_key):
    return db.session.query(AlertLog.id).filter_by(dedup_key=dedup_key).first() is not None


def _record(event_key, channel, member_id, activity_id, dedup_key,
            subject, body, status, error=None):
    # Sem commit por linha: o ciclo comita uma unica vez ao final (autoflush
    # mantem os registros visiveis ao _already_sent dentro do mesmo ciclo).
    db.session.add(AlertLog(event_key=event_key, channel=channel, member_id=member_id,
                            activity_id=activity_id, dedup_key=dedup_key, subject=subject,
                            body=body, status=status, error=error))


def _dispatch(event_key, setting, member, activity, subject, body,
              n_generic=1, ref=None, coletor=None, linha=None):
    """Envia um evento por todos os canais ligados na matriz, com idempotencia.

    O e-mail nao sai aqui: entra no `coletor` e vai num unico e-mail diario por
    pessoa (ver `flush_resumo`). Quem desligou a etapa na sua regua nao recebe
    por nenhum canal. Retorna lista de dicts {channel, status, error}.
    """
    from team import comunicacao
    ref = ref or fuso.hoje()
    out = []
    if member and not comunicacao.quer(member.user_id, event_key):
        return [{"channel": "todos", "status": "etapa_desligada", "error": None}]
    aid = activity.id if activity else None
    mid = member.id if member else None
    base = f"{ref.isoformat()}:{event_key}:{mid}:{aid}"

    # painel
    if setting.painel and member and member.user_id:
        dk = base + ":painel"
        if not _already_sent(dk):
            ok, err = send_panel(member, subject, body)
            _record(event_key, "painel", mid, aid, dk, subject, body,
                    "enviado" if ok else "falha", err)
            out.append({"channel": "painel", "status": "enviado" if ok else "falha",
                        "error": err})

    # push (celular/computador de quem ativou as notificacoes)
    if getattr(setting, "push", False) and member:
        dk = base + ":push"
        if not _already_sent(dk):
            st, err = send_push(event_key, member, activity, subject, body)
            _record(event_key, "push", mid, aid, dk, subject, body, st, err)
            out.append({"channel": "push", "status": st, "error": err})

    # email — vai no e-mail diario unico da pessoa
    if setting.email and member:
        to = member.user.email if member.user else None
        dk = base + ":email"
        if not _already_sent(dk):
            if coletor is not None and to:
                coletor.add(to, member.name, event_key, linha or subject,
                            meta=(event_key, mid, aid, dk))
                out.append({"channel": "email", "status": "no_resumo", "error": None})
            else:
                ok, err = send_email(to, subject, body)
                _record(event_key, "email", mid, aid, dk, subject, body,
                        "enviado" if ok else "simulado", err)
                out.append({"channel": "email", "status": "enviado" if ok else "simulado",
                            "error": err})

    # whatsapp (generico!)
    if setting.whatsapp and member:
        generic = _whatsapp_generic(n_generic)
        to = _member_phone(member)
        dk = base + ":whatsapp"
        if generic and not _already_sent(dk):
            ok, err = send_whatsapp(to, generic)
            _record(event_key, "whatsapp", mid, aid, dk, "(generico)", generic,
                    "enviado" if ok else "simulado", err)
            out.append({"channel": "whatsapp", "status": "enviado" if ok else "simulado",
                        "error": err})
    return out


def _member_phone(member):
    """WhatsApp cadastrado da pessoa (Administracao > Time), em E.164."""
    return normaliza_whatsapp(getattr(member, "whatsapp", None)) if member else None


def _manager():
    return TeamMember.query.filter_by(is_manager=True, active=True).first()


def _liderancas():
    """Usuários do perfil Liderança (quem recebe as escaladas)."""
    return User.query.filter_by(role="lideranca", active=True).all()


# --------------------------------------------------------------------------
# Ciclo de alertas (idempotente por dia) — o "controle e aviso de execucao/atraso"
# --------------------------------------------------------------------------
def _linha(a, ref):
    """Uma linha do e-mail diario para a atividade."""
    partes = [f"“{a.title}”"]
    if a.company:
        partes.append(a.company.name)
    if a.due_date:
        if a.due_date < ref:
            partes.append(f"venceu {a.due_date.strftime('%d/%m')} ({abs(a.days_to_due(ref) or 0)} d.u. de atraso)")
        else:
            partes.append(f"prazo {a.due_date.strftime('%d/%m')}")
    return " — ".join(partes)


def flush_resumo(coletor, dry_run=False):
    """Manda o e-mail diario (um por pessoa) e registra o que entrou nele."""
    from team import comunicacao
    if dry_run:
        return {}
    res = comunicacao.envia_coletor(coletor, PORTAL_URL, send_email)
    falhou = {e: r[1] for e, r in res.items()
              if not r[0] and r[1] not in ("email_desligado", "sem_destinatario", "simulado")}
    if falhou:
        comunicacao.avisa_sistema(
            "email_diario", f"O e-mail diário falhou para {len(falhou)} pessoa(s)",
            "\n".join(f"{e}: {err}" for e, err in list(falhou.items())[:30]))
    for email, d in coletor.por_email.items():
        ok, err, _n = res.get(email, (False, "sem_envio", 0))
        status = "enviado" if ok else ("simulado" if err == "email_desligado" else "falha")
        for etapa, linha, meta in d["itens"]:
            if meta:
                _e, mid, aid, dk = meta
                _record(etapa, "email", mid, aid, dk, (linha or "")[:200], None, status, err)
    db.session.commit()
    return res


def run_alert_cycle(ref=None, dry_run=False, coletor=None):
    """Varre atividades abertas e dispara lembretes/vencimentos/atrasos conforme a matriz.

    Idempotente: cada (dia, evento, membro, atividade, canal) so dispara uma vez.
    Se dry_run=True, apenas conta o que seria enviado (sem registrar/enviar).
    Retorna um resumo.
    """
    from team.engine import add_business_days
    from team import comunicacao
    proprio = coletor is None
    coletor = comunicacao.Coletor() if coletor is None else coletor
    ref = ref or fuso.hoje()
    # dia útil cobre os dias não úteis seguintes: o que vence sáb/dom/feriado sai hoje
    cobre = set(fuso.cobertura(ref)) or {ref}
    settings = {s.event_key: s for s in AlertChannelSetting.query.all()}
    summary = {"lembrete_previo": 0, "vence_hoje": 0, "atraso": 0,
               "por_canal": {}, "detalhe": []}
    if not dry_run and not fuso.pode_avisar(ref):
        # fim de semana/feriado (inclusive "Rodar ciclo agora"): nada sai; o dia útil
        # anterior já cobriu estes dias e o próximo dia útil cobra os atrasos
        summary["pulado"] = "dia não útil"
        return summary

    open_acts = (Activity.query
                 .filter(Activity.status.in_(["pendente", "em_andamento", "bloqueada"]))
                 .filter(Activity.due_provisional.is_(False))
                 .filter(Activity.due_date.isnot(None)).all())

    # "Combinada nova data": fora do app, nada é cobrado até a data combinada
    summary["pausadas"] = sum(1 for a in open_acts if a.cobranca_pausada(ref))
    open_acts = [a for a in open_acts if not a.cobranca_pausada(ref)]

    # agrupa contagem por membro para a mensagem generica do WhatsApp
    per_member_open = {}
    for a in open_acts:
        per_member_open[a.member_id] = per_member_open.get(a.member_id, 0) + 1

    for a in open_acts:
        member = a.member
        n_open = per_member_open.get(a.member_id, 1)

        # --- lembrete previo (X dias uteis antes) ---
        s = settings.get("lembrete_previo")
        if s and a.due_date:
            trigger = add_business_days(a.due_date, -(s.lead_days or 1))
            if trigger == ref and a.due_date > ref and a.due_date not in cobre:
                subject = f"Lembrete: “{a.title}” vence em {a.due_date.strftime('%d/%m')}"
                body = _body(a)
                summary["lembrete_previo"] += 1
                if not dry_run:
                    res = _dispatch("lembrete_previo", s, member, a, subject, body,
                                    n_generic=n_open, ref=ref, coletor=coletor,
                                    linha=_linha(a, ref))
                    _tally(summary, res)

        # --- vence hoje ---
        s = settings.get("vence_hoje")
        if s and a.due_date in cobre:
            subject = (f"Vence hoje: “{a.title}”" if a.due_date == ref else
                       f"Vence {fuso.rotulo_dia(a.due_date)} (fim de semana/feriado): “{a.title}”")
            body = _body(a)
            summary["vence_hoje"] += 1
            if not dry_run:
                res = _dispatch("vence_hoje", s, member, a, subject, body,
                                n_generic=n_open, ref=ref, coletor=coletor,
                                linha=_linha(a, ref))
                _tally(summary, res)

        # --- atraso (com escalada ao gestor) ---
        s = settings.get("atraso")
        if s and a.due_date < ref and a.is_overdue(ref):      # em tolerância ainda não cobra
            atraso_du = abs(a.days_to_due(ref) or 0)
            subject = f"ATRASO: “{a.title}” (venceu {a.due_date.strftime('%d/%m')})"
            body = _body(a)
            summary["atraso"] += 1
            if not dry_run:
                res = _dispatch("atraso", s, member, a, subject, body,
                                n_generic=n_open, ref=ref, coletor=coletor,
                                linha=_linha(a, ref))
                _tally(summary, res)
                # escalada: só o perfil Liderança recebe (a controladoria não)
                if s.escalate_manager:
                    who = member.name if member else "sem responsável"
                    msg = (f"Atividade “{a.title}” de {who} está atrasada "
                           f"({a.due_date.strftime('%d/%m/%Y')}).")
                    for lu in _liderancas():
                        if member and member.user_id == lu.id:
                            continue
                        if not comunicacao.quer(lu.id, "escalada_atraso"):
                            continue
                        dk = f"{ref.isoformat()}:atraso_escalada:{a.id}:{lu.id}"
                        if _already_sent(dk):
                            continue
                        n_esc = Notification(
                            user_id=lu.id, title="Escalada de atraso",
                            message=msg, kind="cobranca", url=f"/atividade/{a.id}")
                        n_esc._sem_push = True     # push segue a coluna da matriz
                        db.session.add(n_esc)
                        _record("atraso", "painel", None, a.id, dk,
                                "Escalada de atraso", msg, "enviado")
                        _tally(summary, [{"channel": "escalada", "status": "enviado"}])
                        if s.email and lu.email:
                            coletor.add(lu.email, lu.display_name, "escalada_atraso",
                                        f"{who}: {_linha(a, ref)}",
                                        meta=("atraso", None, a.id, dk + ":email"))
                        if getattr(s, "push", False) and not _already_sent(dk + ":push"):
                            alvo = TeamMember.query.filter_by(user_id=lu.id).first() \
                                or type("M", (), {"user_id": lu.id, "id": None})()
                            st, err = send_push("atraso", alvo, a, "Escalada de atraso",
                                                "Escalada de atraso\n" + msg)
                            _record("atraso", "push", None, a.id, dk + ":push",
                                    "Escalada de atraso", msg, st, err)
                            _tally(summary, [{"channel": "push", "status": st}])

    if not dry_run:
        db.session.commit()   # persiste todos os AlertLog/Notification do ciclo em lote
        if proprio:
            summary["emails_do_dia"] = len(flush_resumo(coletor))
        log_audit(None, "ciclo_alertas", "team",
                  f"prev={summary['lembrete_previo']} hoje={summary['vence_hoje']} "
                  f"atraso={summary['atraso']}")
    return summary


def _body(a):
    parts = [a.title]
    if a.company:
        parts.append(f"Empresa: {a.company.name}")
    if a.competency:
        parts.append(f"Competência: {a.competency.label}")
    if a.due_date:
        parts.append(f"Prazo: {a.due_date.strftime('%d/%m/%Y')}")
    if a.member:
        parts.append(f"Responsável: {a.member.name}")
    parts.append(f"\nAbra o portal: {PORTAL_URL}/atividade/{a.id}")
    return "\n".join(parts)


def _tally(summary, results):
    for r in results:
        key = f"{r['channel']}:{r['status']}"
        summary["por_canal"][key] = summary["por_canal"].get(key, 0) + 1
