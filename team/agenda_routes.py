# -*- coding: utf-8 -*-
"""Rotas do agendamento: tela interna (cada responsável com a sua agenda) e páginas públicas."""
import fuso
import secrets
from datetime import datetime, timedelta
from functools import wraps

from flask import (render_template, request, redirect, url_for, flash, abort)
from flask_login import login_required, current_user

from models import db, Company, log_audit, set_setting
from team import agenda
from team.models import TeamMember, CompanyAssignment
from team.models_workflow import AgendaJanela, AgendaBloqueio, AgendaLink, Reuniao


def register_agenda_routes(app):

    def team_required(f):
        @wraps(f)
        @login_required
        def wrap(*a, **k):
            if not current_user.is_team:
                abort(403)
            return f(*a, **k)
        return wrap

    def _meu_membro():
        return TeamMember.query.filter_by(user_id=current_user.id).first()

    def _pode_agenda(member_id):
        """Todo o time vê e edita qualquer agenda."""
        if current_user.is_team:
            return True
        m = _meu_membro()
        return bool(m and member_id == m.id)

    def _membro_arg():
        """Agenda em edição: ?membro=ID, 0 = agenda geral. Padrão: a minha."""
        v = request.values.get("membro")
        if v is not None and v != "":
            try:
                n = int(v)
            except ValueError:
                n = None
            return (n or None) if n is not None else None
        m = _meu_membro()
        return m.id if m else None

    ABAS_AGENDA = {"/agenda-reunioes": "agenda", "/reunioes/links": "links", "/reunioes/convites": "convites"}

    def _volta(membro_id):
        """Volta para a aba de onde veio a ação (agenda, links ou convites)."""
        from urllib.parse import urlparse
        origem = urlparse(request.referrer or "").path
        if origem in ABAS_AGENDA:
            return redirect(f"{origem}?membro={membro_id or 0}")
        return redirect(url_for("team_agenda_reunioes", membro=(membro_id or 0)))

    # ==================================================================
    # MARCAR À MÃO (acompanhamento no Report do Fechamento)
    # ==================================================================
    def _pode_marcar(company_id):
        """Qualquer pessoa do time marca a reunião de qualquer empresa."""
        if current_user.is_team:
            return True
        m = _meu_membro()
        resp = agenda.membro_da_empresa(company_id)
        return bool(m and resp and resp.id == m.id)

    @app.route("/agenda/manual", methods=["POST"])
    @team_required
    def team_agenda_manual():
        volta = redirect(url_for("team_reunioes"))
        cid = request.form.get("company_id", type=int)
        if not cid or not _pode_marcar(cid):
            abort(403)
        try:
            ini = datetime.strptime(f"{request.form.get('data', '')} {request.form.get('hora', '')}", "%Y-%m-%d %H:%M")
        except ValueError:
            flash("Informe a data e a hora da reunião.", "warning")
            return volta
        r, erro = agenda.registrar_manual(cid, ini)
        if erro:
            flash(erro, "warning")
            return volta
        log_audit(current_user.id, "reuniao_manual", "reuniao", f"{r.id} {r.nome} {ini:%d/%m %H:%M}")
        falhas = getattr(r, "_falhas", [])
        flash(f"Reunião de {r.nome} marcada em {ini:%d/%m às %H:%M}. O convite foi enviado a todos os envolvidos da empresa."
              + (f" Atenção: falha em {len(falhas)} envio(s)." if falhas else ""), "warning" if falhas else "success")
        return volta

    @app.route("/agenda/<int:rid>/remarcar", methods=["POST"])
    @team_required
    def team_agenda_remarcar(rid):
        """Remarca a reunião de uma empresa: cancela o convite anterior e cria o novo."""
        volta = redirect(url_for("team_reunioes"))
        r = db.session.get(Reuniao, rid) or abort(404)
        if not _pode_marcar(r.company_id):
            abort(403)
        try:
            ini = datetime.strptime(f"{request.form.get('data', '')} {request.form.get('hora', '')}", "%Y-%m-%d %H:%M")
        except ValueError:
            flash("Informe a nova data e a hora da reunião.", "warning")
            return volta
        antes = r.inicio
        novo, erro = agenda.remarcar(r, ini)
        if erro:
            flash(erro, "warning")
            return volta
        log_audit(current_user.id, "reuniao_remarcada", "reuniao",
                  f"{r.id}->{novo.id} {r.nome} {antes:%d/%m %H:%M} -> {ini:%d/%m %H:%M}")
        falhas = getattr(novo, "_falhas", [])
        flash(f"Reunião de {novo.nome} remarcada para {ini:%d/%m às %H:%M}. O convite anterior foi cancelado e o novo foi enviado a todos."
              + (f" Atenção: falha em {len(falhas)} envio(s)." if falhas else ""),
              "warning" if falhas else "success")
        return volta

    @app.route("/agenda/manual/<int:rid>/remover", methods=["POST"])
    @team_required
    def team_agenda_manual_remover(rid):
        r = db.session.get(Reuniao, rid) or abort(404)
        if r.link_id is not None or not _pode_marcar(r.company_id):
            abort(403)                   # só as marcadas à mão; as da empresa seguem o fluxo próprio
        agenda.cancelar(r)
        log_audit(current_user.id, "reuniao_manual_removida", "reuniao", str(rid))
        flash(f"Reunião de {r.nome} removida e o cancelamento foi enviado a todos os envolvidos.", "success")
        return redirect(url_for("team_reunioes"))

    # ==================================================================
    # TELA INTERNA
    # ==================================================================
    @app.route("/agenda-reunioes")
    @app.route("/reunioes/links")
    @app.route("/reunioes/convites")
    @team_required
    def team_agenda_reunioes():
        from team.models_workflow import ListaEmail
        gestao = current_user.is_team
        aba = ABAS_AGENDA.get(request.path, "agenda")
        membro_id = _membro_arg()
        if not _pode_agenda(membro_id):
            membro_id = (_meu_membro().id if _meu_membro() else None)
            if not _pode_agenda(membro_id):
                abort(403)
        membros = (TeamMember.query.filter_by(active=True).order_by(TeamMember.name).all()
                   if gestao else [m for m in [_meu_membro()] if m])
        agora = fuso.agora()
        conflito = None
        if request.args.get("conf"):
            dias_c = [int(x) for x in request.args.getlist("dia") if x.isdigit()]
            ini_c, fim_c = request.args.get("inicio", ""), request.args.get("fim", "")
            try:
                i1, f1 = agenda._hm(ini_c), agenda._hm(fim_c)
                sob = [j for j in AgendaJanela.query.filter(AgendaJanela.member_id == membro_id,
                                                            AgendaJanela.weekday.in_(dias_c)).all()
                       if agenda._hm(j.inicio) < f1 and agenda._hm(j.fim) > i1]
                if sob:
                    conflito = {"dias": dias_c, "inicio": ini_c, "fim": fim_c, "existentes": sob}
            except Exception:
                conflito = None
        links = {l.company_id: l for l in AgendaLink.query.filter(AgendaLink.teste_email.is_(None)).all()}
        simulacoes = AgendaLink.query.filter(AgendaLink.teste_email.isnot(None)).order_by(AgendaLink.id.desc()).all()
        real = db.or_(Reuniao.teste.is_(False), Reuniao.teste.is_(None))
        q_prox = Reuniao.query.filter(Reuniao.status == "marcada", Reuniao.fim >= agora, real)
        q_pass = Reuniao.query.filter(Reuniao.fim < agora, real)
        if not gestao:
            q_prox = q_prox.filter(Reuniao.member_id == membro_id)
            q_pass = q_pass.filter(Reuniao.member_id == membro_id)
        empresas = []
        if gestao:
            for c in Company.query.filter_by(active=True).order_by(Company.name).all():
                mem = agenda.membro_da_empresa(c.id)
                asg = CompanyAssignment.query.filter_by(company_id=c.id).first()
                empresas.append({"c": c, "link": links.get(c.id), "resp": mem, "aid": asg.id if asg else 0,
                                 "dia": agenda.dia_reuniao(c.id),
                                 "regra": agenda.regra_do_dia(c.id),
                                 "reuniao": agenda.reuniao_do_ciclo(c.id)})
        return render_template(
            "team/agenda_reunioes.html", cfg=agenda.cfg, ativo=agenda.ativo(), dias=agenda.DIAS,
            gestao=gestao, aba=aba, membros=membros, membro_id=membro_id,
            segmentos=sorted({a.segment for a in CompanyAssignment.query.all() if a.segment}),
            membro=(db.session.get(TeamMember, membro_id) if membro_id else None),
            janelas=AgendaJanela.query.filter(AgendaJanela.member_id == membro_id)
            .order_by(AgendaJanela.weekday, AgendaJanela.inicio).all(),
            bloqueios=AgendaBloqueio.query.filter(
                AgendaBloqueio.fim >= agora,
                db.or_(AgendaBloqueio.member_id == membro_id, AgendaBloqueio.member_id.is_(None)))
            .order_by(AgendaBloqueio.inicio).all(),
            empresas=empresas, geral=links.get(None), url_publica=agenda.url_publica,
            simulacoes=simulacoes, conflito=conflito,
            ha_duplicadas=(lambda js: len({(j.weekday, j.inicio, j.fim) for j in js}) < len(js))(
                AgendaJanela.query.filter(AgendaJanela.member_id == membro_id).all()),
            proximas=q_prox.order_by(Reuniao.inicio).all(),
            passadas=q_pass.order_by(Reuniao.inicio.desc()).limit(10).all(),
            fixos=ListaEmail.query.filter_by(tipo="agenda").count())

    @app.route("/agenda-reunioes/config", methods=["POST"])
    @team_required
    def team_agenda_config():
        f = request.form
        set_setting("ag_ativo", "1" if f.get("ativo") else "0")
        for chave, campo, lo, hi in (("ag_duracao", "duracao", 10, 240),
                                     ("ag_antecedencia_h", "antecedencia", 0, 720),
                                     ("ag_janela_dias", "janela", 1, 180)):
            v = f.get(campo, type=int)
            if v is not None and lo <= v <= hi:
                set_setting(chave, str(v))
        off = f.get("offset_du", type=int)
        if off is not None and 0 <= off <= 15:
            set_setting("ag_offset_du", str(off))
        mr = f.get("max_remarcacoes", type=int)
        if mr is not None and 0 <= mr <= 99:
            set_setting("ag_max_remarcacoes", str(mr))
        set_setting("ag_titulo", (f.get("titulo") or "").strip()[:120] or agenda.PADRAO["ag_titulo"])
        set_setting("ag_local", (f.get("local") or "").strip()[:240])
        set_setting("ag_organizador", ";".join(agenda.emails_da_lista(f.get("organizador"))))
        db.session.commit()
        flash("Configuração do agendamento salva.", "success")
        return _volta(_membro_arg())

    @app.route("/agenda-reunioes/janela", methods=["POST"])
    @team_required
    def team_agenda_janela_add():
        mid = _membro_arg()
        if not _pode_agenda(mid):
            abort(403)
        dias = [int(x) for x in request.form.getlist("dia") if x.isdigit() and 0 <= int(x) <= 6]
        ini, fim = request.form.get("inicio") or "", request.form.get("fim") or ""
        try:
            ok = agenda._hm(ini) < agenda._hm(fim)
        except Exception:
            ok = False
        if not dias or not ok:
            flash("Escolha os dias e um horário inicial antes do final.", "warning")
            return _volta(mid)
        i1, f1 = agenda._hm(ini), agenda._hm(fim)
        existentes = AgendaJanela.query.filter(AgendaJanela.member_id == mid,
                                               AgendaJanela.weekday.in_(dias)).all()
        sobrepoe = [j for j in existentes if agenda._hm(j.inicio) < f1 and agenda._hm(j.fim) > i1]
        acao = request.form.get("acao")
        if sobrepoe and acao not in ("substituir", "somar"):
            # não grava nada: pergunta o que fazer (substituir ou somar mesmo assim)
            from urllib.parse import urlencode
            qs = urlencode([("membro", mid or 0), ("conf", 1), ("inicio", ini), ("fim", fim)]
                           + [("dia", d) for d in dias])
            return redirect(url_for("team_agenda_reunioes") + "?" + qs + "#horarios")
        if acao == "substituir":
            for j in sobrepoe:
                db.session.delete(j)
        n = 0
        for d in dias:
            ja = any(j.weekday == d and j.inicio == ini and j.fim == fim and j not in sobrepoe_ou_vazio(acao, sobrepoe)
                     for j in existentes)
            if not ja:
                db.session.add(AgendaJanela(member_id=mid, weekday=d, inicio=ini, fim=fim))
                n += 1
        db.session.commit()
        flash(f"{n} horário(s) incluído(s)." + (" Os que já existiam foram substituídos." if acao == "substituir" and sobrepoe else "")
              + ("" if n == len(dias) else " Os idênticos já cadastrados foram ignorados."), "success")
        return _volta(mid)

    def sobrepoe_ou_vazio(acao, sobrepoe):
        return sobrepoe if acao == "substituir" else []

    @app.route("/agenda-reunioes/janela/duplicadas", methods=["POST"])
    @team_required
    def team_agenda_janela_dup():
        """Apaga horários IDÊNTICOS repetidos da agenda (mantém um de cada)."""
        mid = _membro_arg()
        if not _pode_agenda(mid):
            abort(403)
        vistos, n = set(), 0
        for j in AgendaJanela.query.filter(AgendaJanela.member_id == mid).order_by(AgendaJanela.id).all():
            k = (j.weekday, j.inicio, j.fim)
            if k in vistos:
                db.session.delete(j)
                n += 1
            vistos.add(k)
        db.session.commit()
        flash(f"{n} horário(s) repetido(s) removido(s)." if n else "Não havia horários repetidos.", "success")
        return _volta(mid)

    @app.route("/agenda-reunioes/janela/<int:jid>/remover", methods=["POST"])
    @team_required
    def team_agenda_janela_del(jid):
        j = db.session.get(AgendaJanela, jid) or abort(404)
        if not _pode_agenda(j.member_id):
            abort(403)
        mid = j.member_id
        db.session.delete(j)
        db.session.commit()
        return _volta(mid)

    @app.route("/agenda-reunioes/bloqueio", methods=["POST"])
    @team_required
    def team_agenda_bloqueio_add():
        mid = _membro_arg()
        if not _pode_agenda(mid):
            abort(403)
        try:
            d1 = datetime.strptime(request.form.get("inicio_dia") + " " + (request.form.get("inicio_hora") or "00:00"), "%Y-%m-%d %H:%M")
            d2 = datetime.strptime((request.form.get("fim_dia") or request.form.get("inicio_dia")) + " " + (request.form.get("fim_hora") or "23:59"), "%Y-%m-%d %H:%M")
        except (TypeError, ValueError):
            flash("Informe o dia (e, se quiser, o horário) do bloqueio.", "warning")
            return _volta(mid)
        if d2 <= d1:
            flash("O fim precisa ser depois do início.", "warning")
            return _volta(mid)
        para_todos = bool(request.form.get("todos")) and current_user.is_team
        db.session.add(AgendaBloqueio(member_id=(None if para_todos else mid), inicio=d1, fim=d2,
                                      motivo=(request.form.get("motivo") or "").strip()[:160] or None))
        db.session.commit()
        flash("Período bloqueado" + (" para todas as agendas." if para_todos else "."), "success")
        return _volta(mid)

    @app.route("/agenda-reunioes/bloqueio/<int:bid>/remover", methods=["POST"])
    @team_required
    def team_agenda_bloqueio_del(bid):
        b = db.session.get(AgendaBloqueio, bid) or abort(404)
        if b.member_id is None and not current_user.is_team:
            abort(403)
        if b.member_id is not None and not _pode_agenda(b.member_id):
            abort(403)
        mid = b.member_id
        db.session.delete(b)
        db.session.commit()
        return _volta(_membro_arg() if mid is None else mid)

    @app.route("/agenda-reunioes/links/salvar", methods=["POST"])
    @team_required
    def team_agenda_links_salvar():
        """Salva de uma vez as linhas editadas de 'Links por empresa'."""
        f, alterados, avisou = request.form, 0, False
        for c in Company.query.filter_by(active=True).all():
            if f.get(f"c{c.id}_presente") != "1":
                continue
            l = AgendaLink.query.filter_by(company_id=c.id, teste_email=None).first()
            fixo_txt, off = f.get(f"c{c.id}_dia_fixo"), f.get(f"c{c.id}_offset_du", type=int)
            try:
                fixo = datetime.strptime(fixo_txt, "%Y-%m-%d").date() if fixo_txt else None
            except ValueError:
                fixo = None
            off = off if (off is not None and 0 <= off <= 15 and not fixo) else None
            dur_txt = (f.get(f"c{c.id}_duracao") or "").strip()
            dur = _minutos(dur_txt)
            if dur_txt and dur is None and not avisou:
                flash("Duração fora do limite (10 a 480 minutos): mantive a anterior onde o valor era inválido.", "warning")
                avisou = True
            local = (f.get(f"c{c.id}_local") or "").strip()[:300] or None
            lider = bool(f.get(f"c{c.id}_lider"))
            if l or fixo or off is not None or dur or local or lider:   # não cria link à toa
                l = l or agenda.link_da_empresa(c.id)
                antes = (l.dia_fixo, l.offset_du, l.duracao, l.local, bool(l.copiar_lider))
                l.dia_fixo, l.offset_du = fixo, off
                if dur or not dur_txt:
                    l.duracao = dur
                l.local, l.copiar_lider = local, lider
                if antes != (l.dia_fixo, l.offset_du, l.duracao, l.local, bool(l.copiar_lider)):
                    alterados += 1
            avisar = bool(f.get(f"c{c.id}_avisar"))
            if bool(c.avisar_prazo) != avisar:
                c.avisar_prazo = avisar
                alterados += 1
        db.session.commit()
        log_audit(current_user.id, "agenda_links_salvos", "company", f"{alterados} alteradas")
        flash(f"{alterados} empresa(s) salva(s)." if alterados else "Nenhuma alteração para salvar.",
              "success" if alterados else "info")
        return _volta(_membro_arg())

    @app.route("/agenda-reunioes/link/<int:cid>/<acao>", methods=["POST"])
    @team_required
    def team_agenda_link(cid, acao):
        """cid = id da empresa (0 = link geral)."""
        comp = cid or None
        l = AgendaLink.query.filter_by(company_id=comp, teste_email=None).first()
        if acao == "criar" and not l:
            agenda.link_da_empresa(comp)
        elif l and acao == "alternar":
            l.active = not l.active
        elif l and acao == "renovar":
            l.token = secrets.token_urlsafe(16)
            l.active = True
            flash("Novo link gerado: o anterior deixou de funcionar.", "success")
        db.session.commit()
        return _volta(_membro_arg())

    @app.route("/agenda-reunioes/link/<int:cid>/lider", methods=["POST"])
    @team_required
    def team_agenda_link_lider(cid):
        """Liga/desliga “copiar líder” no convite desta empresa."""
        l = agenda.link_da_empresa(cid or None)
        l.copiar_lider = bool(request.form.get("copiar"))
        db.session.commit()
        flash(("Os líderes passam a receber o convite desta empresa." if l.copiar_lider
               else "Os líderes deixam de receber cópia do convite desta empresa."), "success")
        return _volta(_membro_arg())

    @app.route("/agenda-reunioes/link/lider-todas", methods=["POST"])
    @team_required
    def team_agenda_link_lider_todas():
        valor = request.form.get("valor") == "1"
        n = 0
        for c in Company.query.filter_by(active=True).all():
            l = agenda.link_da_empresa(c.id)
            if bool(l.copiar_lider) != valor:
                l.copiar_lider = valor
                n += 1
        db.session.commit()
        flash(f"“Copiar líder” {'ligado' if valor else 'desligado'} em {n} empresa(s).", "success")
        return _volta(_membro_arg())

    @app.route("/agenda-reunioes/link/<int:cid>/dia", methods=["POST"])
    @team_required
    def team_agenda_link_dia(cid):
        """Define o dia da reunião de UMA empresa: data fixa, ou N dias úteis após o prazo,
        ou volta para a regra geral (campos vazios)."""
        l = agenda.link_da_empresa(cid or None)
        fixo = request.form.get("dia_fixo")
        off = request.form.get("offset_du", type=int)
        try:
            l.dia_fixo = datetime.strptime(fixo, "%Y-%m-%d").date() if fixo else None
        except ValueError:
            l.dia_fixo = None
        l.offset_du = off if (off is not None and 0 <= off <= 15 and not l.dia_fixo) else None
        db.session.commit()
        log_audit(current_user.id, "agenda_dia_empresa", "company", f"{cid} fixo={l.dia_fixo} off={l.offset_du}")
        flash("Dia da reunião da empresa atualizado.", "success")
        return _volta(_membro_arg())

    @app.route("/agenda-reunioes/link/<int:cid>/estender", methods=["POST"])
    @team_required
    def team_agenda_link_estender(cid):
        """Libera (ou fecha) o dia útil seguinte ao da reunião só para esta empresa.
        Gestão: qualquer empresa; profissional: as da própria carteira."""
        if not _pode_marcar(cid):
            abort(403)
        if request.form.get("acao") == "fechar":
            agenda.fecha_dia_extra(cid)
            log_audit(current_user.id, "agenda_dia_extra_fechado", "company", str(cid))
            flash("Dia extra fechado: a empresa volta a só ter o dia da reunião.", "success")
        else:
            ate = agenda.libera_dia_extra(cid)
            if ate:
                log_audit(current_user.id, "agenda_dia_extra_liberado", "company", f"{cid} até {ate}")
                flash(f"Liberado também {ate:%d/%m} para esta empresa (vale só neste ciclo).", "success")
            else:
                flash("A empresa ainda não tem dia de reunião definido.", "warning")
        if request.form.get("voltar") == "report":
            return redirect(url_for("team_reunioes"))
        return _volta(_membro_arg())

    @app.route("/reunioes")
    @team_required
    def team_reunioes():
        """Reuniões de resultados: quem já marcou, marcar à mão, remarcar, 2º dia, reenviar."""
        from team import report_fechamento as rf
        from models import Competency, current_competency
        comp = current_competency()
        cid = request.args.get("comp", type=int)
        if cid:
            comp = db.session.get(Competency, cid) or comp
        q = rf.montar(comp, fuso.hoje())
        return render_template("team/reunioes.html", comp=comp, reunioes=rf.tabela_reunioes(comp, q),
                               competencias=Competency.query.order_by(
                                   Competency.year.desc(), Competency.month.desc()).limit(12).all())

    def _minutos(txt):
        try:
            n = int(txt)
        except (TypeError, ValueError):
            return None
        return n if 10 <= n <= 480 else None

    @app.route("/agenda-reunioes/link/<int:cid>/duracao", methods=["POST"])
    @team_required
    def team_agenda_link_duracao(cid):
        """Duração da reunião de UMA empresa (vazio = usa a padrão)."""
        txt = (request.form.get("duracao") or "").strip()
        n = _minutos(txt)
        if txt and n is None:
            flash("Informe a duração em minutos, entre 10 e 480.", "warning")
            return _volta(_membro_arg())
        l = agenda.link_da_empresa(cid)
        l.duracao = n
        db.session.commit()
        log_audit(current_user.id, "agenda_duracao_empresa", "company", f"{cid}: {n}")
        flash(f"Duração da reunião da empresa: {n} min." if n else "Empresa volta a usar a duração padrão.", "success")
        return _volta(_membro_arg())

    @app.route("/agenda-reunioes/duracao-segmento", methods=["POST"])
    @team_required
    def team_agenda_duracao_segmento():
        """Mesma duração para todas as empresas de um segmento (ex.: Distribuição de energia)."""
        seg = (request.form.get("segmento") or "").strip()
        txt = (request.form.get("duracao") or "").strip()
        n = _minutos(txt)
        if not seg or (txt and n is None):
            flash("Escolha o segmento e uma duração entre 10 e 480 minutos.", "warning")
            return _volta(_membro_arg())
        ids = [a.company_id for a in CompanyAssignment.query.filter_by(segment=seg).all()]
        for cid in ids:
            agenda.link_da_empresa(cid).duracao = n
        db.session.commit()
        log_audit(current_user.id, "agenda_duracao_segmento", "segment", f"{seg}: {n} ({len(ids)} empresas)")
        flash(f"{len(ids)} empresa(s) de {seg}: reunião de {n} min." if n
              else f"{len(ids)} empresa(s) de {seg} voltam à duração padrão.", "success")
        return _volta(_membro_arg())

    @app.route("/agenda-reunioes/link/<int:cid>/reenviar", methods=["POST"])
    @team_required
    def team_agenda_link_reenviar(cid):
        """Reenvia o e-mail da reunião: o convite, se já está marcada; senão, o e-mail com o link."""
        from team import avisos_empresas as av
        c = db.session.get(Company, cid) or abort(404)
        reu = agenda.reuniao_do_ciclo(cid)
        if reu:
            falhas = agenda.reenviar_convite(reu)
            log_audit(current_user.id, "agenda_convite_reenviado", "reuniao", f"{reu.id} {c.name}")
            if falhas:
                flash(f"Convite de {c.name} reenviado, com falha em {len(falhas)} envio(s).", "warning")
            else:
                flash(f"Convite da reunião de {c.name} ({reu.inicio:%d/%m às %H:%M}) reenviado a todos os participantes.", "success")
        else:
            ok, msg = av.reenvia_link(c, quem=current_user.id)
            if ok:
                log_audit(current_user.id, "agenda_link_reenviado", "company", f"{cid} {c.name}")
                flash(f"Link de agendamento de {c.name} reenviado para {msg}.", "success")
            else:
                flash(msg, "warning")
        if request.form.get("voltar") == "report":
            return redirect(url_for("team_reunioes"))
        return _volta(_membro_arg())

    @app.route("/agenda-reunioes/link/<int:cid>/local", methods=["POST"])
    @team_required
    def team_agenda_link_local(cid):
        """Local / link do Teams de UMA empresa (vazio = usa o geral)."""
        l = agenda.link_da_empresa(cid)
        l.local = (request.form.get("local") or "").strip()[:300] or None
        db.session.commit()
        log_audit(current_user.id, "agenda_local_empresa", "company", str(cid))
        flash("Local / link do Teams da empresa salvo." if l.local else "Empresa volta a usar o local geral.", "success")
        return _volta(_membro_arg())

    @app.route("/agenda-reunioes/teste", methods=["POST"])
    @team_required
    def team_agenda_teste():
        """Convite de teste para o e-mail de quem clicou (ninguém mais recebe)."""
        cid = request.form.get("company_id", type=int) or None
        destino = (request.form.get("destino") or "").strip().lower()
        if "@" not in destino or "." not in destino.split("@")[-1]:
            flash("Informe um e-mail válido para receber o teste.", "warning")
            return _volta(_membro_arg())
        (ok, err), quando = agenda.enviar_teste(destino, cid)
        flash(f"Convite de teste enviado para {destino} ({quando}). Abra o anexo no Outlook." if ok
              else f"Não foi possível enviar o teste: {err}. Em Comunicação, veja se o canal de e-mail está ativo.",
              "success" if ok else "warning")
        return _volta(_membro_arg())

    @app.route("/agenda-reunioes/simular", methods=["POST"])
    @team_required
    def team_agenda_simular():
        """Simula a jornada: e-mail de aviso com o link de agendamento -> a empresa marca ->
        convite -> cancelamento. TUDO chega só ao e-mail indicado; nada vai às pessoas reais
        e a reserva não ocupa a agenda real."""
        from team import alerts as al, avisos_empresas as av
        from models import current_competency
        cid = request.form.get("company_id", type=int) or None
        destino = (request.form.get("destino") or "").strip().lower()
        kind = request.form.get("tipo") if request.form.get("tipo") in ("data", "vence") else "data"
        c = db.session.get(Company, cid) if cid else None
        if not c or "@" not in destino or "." not in destino.split("@")[-1]:
            flash("Escolha a empresa e informe o e-mail que vai receber a simulação.", "warning")
            return _volta(_membro_arg())
        link = agenda.criar_simulacao(c.id, destino)
        comp = current_competency()
        prazo, du = av.prazo_da_empresa(c.id, comp)
        url = agenda.url_publica(link)
        assunto, corpo_av, html_av = av.montar_aviso(kind, c, comp, prazo, du, agendar=url)
        assunto = "[SIMULAÇÃO] " + assunto
        topo = (f"SIMULAÇÃO da jornada — empresa {c.name}. Este e-mail só foi para você; a empresa não recebeu nada.\n"
                "Passo a passo: 1) leia o aviso abaixo  2) clique em “Clique aqui”  3) escolha um horário e confirme  "
                "4) o convite chega neste mesmo endereço, direto na mensagem  5) teste o cancelamento pelo link do convite.\n\n"
                "----- e-mail que a empresa recebe -----\n\n")
        corpo = topo + corpo_av
        html_sim = ('<div style="background:#FFF4D6;border:1px solid #B5832A;padding:8px 10px;margin-bottom:12px;'
                    'font:13px Segoe UI,Arial,sans-serif;"><b>SIMULAÇÃO</b> — este e-mail só foi para você; a empresa não recebeu nada. '
                    '1) clique em “Clique aqui” 2) escolha um horário e confirme 3) o convite chega neste endereço, direto na mensagem 4) teste o cancelamento.</div>'
                    + html_av)
        ok, err = al.send_email(destino, assunto, corpo, lista=True, html=html_sim)
        log_audit(current_user.id, "agenda_simulacao", "company", f"{c.id} -> {destino}")
        if ok:
            flash(f"Simulação iniciada: o aviso de {c.name} foi para {destino}. Abra o e-mail, clique no link e marque um horário.", "success")
        else:
            flash(f"O e-mail não saiu ({err}), mas o link de simulação foi criado: use “Abrir página” na tabela abaixo. "
                  "Confira em Comunicação se o canal de e-mail está ativo.", "warning")
        return _volta(_membro_arg())

    @app.route("/agenda-reunioes/simulacao/<int:lid>/encerrar", methods=["POST"])
    @team_required
    def team_agenda_simulacao_encerrar(lid):
        l = AgendaLink.query.filter(AgendaLink.id == lid, AgendaLink.teste_email.isnot(None)).first() or abort(404)
        agenda.encerrar_simulacao(l)
        flash("Simulação encerrada: link e reservas de teste apagados.", "success")
        return _volta(_membro_arg())

    @app.route("/agenda-reunioes/<int:rid>/cancelar", methods=["POST"])
    @team_required
    def team_agenda_cancelar(rid):
        r = db.session.get(Reuniao, rid) or abort(404)
        if not _pode_agenda(r.member_id):
            abort(403)
        agenda.cancelar(r)
        log_audit(current_user.id, "reuniao_cancelada", "reuniao", str(rid))
        flash("Reunião cancelada e o cancelamento foi enviado aos participantes.", "success")
        return _volta(r.member_id)

    # ==================================================================
    # PÁGINAS PÚBLICAS (sem login) — só mostram horários livres
    # ==================================================================
    @app.route("/agendar/<token>", methods=["GET", "POST"])
    def agendar_publico(token):
        l = AgendaLink.query.filter_by(token=token, active=True).first()
        if not l or not agenda.ativo():
            return render_template("agendar.html", indisponivel=True), 404
        erro, feito = None, None
        ja = agenda.reuniao_ja_marcada(l)
        if request.method == "POST" and not ja:
            try:
                inicio = datetime.strptime(request.form.get("horario") or "", "%Y-%m-%dT%H:%M")
            except ValueError:
                inicio = None
            if not inicio:
                erro = "Escolha um horário."
            else:
                feito, erro = agenda.reservar(l, inicio, email=request.form.get("email"))
        if feito:
            ja = None
        elif not ja:
            ja = agenda.reuniao_ja_marcada(l)   # alguém pode ter marcado agora há pouco
        livres, mem = ({}, agenda.membro_da_empresa(l.company_id)) if (feito or ja) else agenda.livres_do_link(l)
        dia = agenda.dia_reuniao(l.company_id) if l.company_id else None
        return render_template("agendar.html", link=l, livres=livres, erro=erro, feito=feito, ja=ja,
                               titulo=agenda.cfg("ag_titulo"), local=agenda.local_da_empresa(l.company_id),
                               duracao=agenda.duracao_da_empresa(l.company_id), dias=agenda.DIAS,
                               responsavel=(mem.name if mem else None), dia=dia,
                               dias_ok=(agenda.dias_reuniao(l.company_id) if l.company_id else []),
                               precisa_email=(not l.company_id and not l.teste_email),
                               pre_email=request.form.get("email", ""))

    @app.route("/agendar/cancelar/<token>", methods=["GET", "POST"])
    def agendar_cancelar(token):
        from team import avisos_empresas as av
        r = Reuniao.query.filter_by(token_cancelar=token).first() or abort(404)
        feito = False
        sit = agenda.situacao_remarcacao(r) if r.status == "marcada" else None
        if request.method == "POST" and r.status == "marcada" and not (sit and sit["bloqueada"]):
            agenda.cancelar(r)
            feito = True
        return render_template("agendar.html", cancelar=r, feito_cancel=feito, sit=sit,
                               contato=av.COPIA_CONTROLADORIA, titulo=agenda.cfg("ag_titulo"))
