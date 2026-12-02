# -*- coding: utf-8 -*-
"""Centro de Administracao — cadastro de todos os dados-mestre do portal.

Reune num so lugar o que antes estava disperso (ou so existia via seed):
  Organizacao      -> Empresas e Usuarios (CRUD completo)
  Time             -> Membros e Carteira (empresa x pessoa x entregas)
  Fechamento       -> atalho para /gestao (competencias, prazos, regua)

Acessivel por ADMINISTRADOR e CONTROLADORIA (mesma regra da /gestao).
"""
import os
import shutil
from datetime import datetime
from functools import wraps

from flask import (render_template, request, redirect, url_for, flash, abort, jsonify)
from flask_login import login_required, current_user
from werkzeug.utils import secure_filename

from config import Config
from models import (db, User, Company, Competency,
                    get_setting, set_setting, log_audit)
from team.models import TeamMember, CompanyAssignment, Cluster
from team.models_workflow import Segment, Panel
from team.models import Indicator

ROLE_LABELS = [("gestor", "Gestor"), ("senior", "Analista Sênior"),
               ("pleno", "Analista Pleno"), ("especialista", "Especialista")]
DELIVERABLES = ["Painel", "Endividamento", "Consolidação"]   # = selos das macro-atividades
FLOWS = ["Próprio", "Terceiro", "Verificar"]
RESPONSIBILITIES = ["J&F", "Terceiro"]
DEFAULT_PASSWORD = "jfsa@2026T"


def _int(v):
    try:
        return int(v) if v not in (None, "", "None") else None
    except (ValueError, TypeError):
        return None


def _float(v):
    try:
        return float(str(v).replace(",", ".")) if v not in (None, "") else None
    except (ValueError, TypeError):
        return None


def _bool(v):
    return str(v).lower() in ("1", "true", "on", "yes", "sim")


def _whats(v):
    """Normaliza o WhatsApp digitado para E.164 (vazio -> None)."""
    from team.alerts import normaliza_whatsapp
    return normaliza_whatsapp(v)


def register_admin_routes(app):

    def admin_required(f):
        """Todo o time usa a Administração (menos Usuários, que tem decorador próprio)."""
        @wraps(f)
        @login_required
        def wrap(*a, **k):
            if not current_user.is_team:
                abort(403)
            return f(*a, **k)
        return wrap

    def usuarios_required(f):
        """Criar e gerir usuários: só administrador/controladoria/liderança."""
        @wraps(f)
        @login_required
        def wrap(*a, **k):
            if not current_user.is_controladoria:
                abort(403)
            return f(*a, **k)
        return wrap

    def entidades_required(f):
        """Entidades: controladoria/admin (tudo) e profissional (só os clusters dele)."""
        @wraps(f)
        @login_required
        def wrap(*a, **k):
            if not current_user.is_team:
                abort(403)
            return f(*a, **k)
        return wrap

    def _restrito():
        return False        # todo o time vê todas as abas; só Usuários é reservada

    def _ids_permitidos():
        """None = sem limite. Entidades são um recurso de todo o time (o profissional só
        tem a visão restrita em atividades, projetos e indicadores)."""
        return None

    # ==================================================================
    # PAGINA PRINCIPAL
    # ==================================================================
    @app.route("/admin")
    @entidades_required
    def admin():
        companies = Company.query.order_by(Company.name).all()
        users = User.query.order_by(User.role, User.display_name).all()
        members = TeamMember.query.order_by(db.func.lower(TeamMember.name)).all()
        clusters = Cluster.query.order_by(Cluster.sort_order, Cluster.name).all()
        ordem_cl = {c.id: i for i, c in enumerate(clusters)}
        permitidos = _ids_permitidos()
        assignments = sorted((a for a in CompanyAssignment.query.join(Company).all()
                              if permitidos is None or a.id in permitidos),
                             key=lambda a: (ordem_cl.get(a.cluster_id, 10**6), (a.segment or "~").lower(),
                                            a.company.name.lower()))
        comps = Competency.query.order_by(Competency.year.desc(),
                                          Competency.month.desc()).all()
        # empresas ainda sem linha na carteira (o furo que travava a operacao)
        assigned = {a.company_id for a in assignments}
        orphan_companies = [c for c in companies if c.id not in assigned and c.active]
        # modulo de Consolidacao removido nesta versao — sem template/manifesto
        tpl_info = None
        man = None
        seg_objs = (Segment.query.order_by(Segment.sort_order, Segment.name).all())
        segments = [s.name for s in seg_objs if s.active]
        panels = Panel.query.order_by(db.func.lower(Panel.name)).all()
        from team.models import IndicatorDef
        defs = (IndicatorDef.query.filter_by(active=True)
                .order_by(IndicatorDef.sort_order, IndicatorDef.title).all())
        return render_template(
            "admin.html", companies=companies, users=users, members=members,
            defs=defs, clusters=clusters,
            assignments=assignments, competencies=comps,
            orphan_companies=orphan_companies, tpl=tpl_info, man=man,
            role_labels=ROLE_LABELS, deliverables=DELIVERABLES, flows=FLOWS,
            responsibilities=RESPONSIBILITIES, segments=segments, seg_objs=seg_objs,
            panels=panels,
            default_password=DEFAULT_PASSWORD, restrito=_restrito(),
            pode_usuarios=current_user.is_controladoria,
            tab=request.args.get("tab", "time"),
            mod_consolidacao=str(get_setting("mod_consolidacao", "0")) == "1",
            competencia_atual_id=(int(get_setting("competencia_atual_id"))
                                  if get_setting("competencia_atual_id") else None),
            sched=_scheduler_info())

    def _scheduler_info():
        import scheduler as sched
        return {
            "status": sched.status(),
            "enabled": str(get_setting("scheduler_enabled", "1")) == "1",
            "hour": __import__("team.comunicacao", fromlist=["x"]).hora_envio_txt(),
            "weekday": int(get_setting("digest_weekday", 0) or 0),
            "last_alertas": get_setting("last_alertas"),
            "last_cobrancas": get_setting("last_cobrancas"),
            "last_resumo": get_setting("last_resumo"),
        }

    def _back(tab):
        return redirect(url_for("admin", tab=tab))

    # ==================================================================
    # TIME — MEMBROS
    # ==================================================================
    @app.route("/admin/member", methods=["POST"])
    @admin_required
    def admin_member_create():
        name = (request.form.get("name") or "").strip()
        if not name:
            flash("Informe o nome do membro.", "danger")
            return _back("time")
        m = TeamMember(
            name=name,
            role_label=request.form.get("role_label") or "especialista",
            user_id=_int(request.form.get("user_id")),
            panel_id=_int(request.form.get("panel_id")),
            is_manager=_bool(request.form.get("is_manager")),
            color=request.form.get("color") or "#1d5da8",
            whatsapp=_whats(request.form.get("whatsapp")),
            sort_order=_int(request.form.get("sort_order")) or 100,
            active=True)
        db.session.add(m)
        db.session.commit()
        log_audit(current_user.id, "membro_criado", "team_member", name)
        flash(f"Membro '{name}' cadastrado.", "success")
        return _back("time")

    @app.route("/admin/member/<int:mid>", methods=["POST"])
    @admin_required
    def admin_member_update(mid):
        m = db.session.get(TeamMember, mid) or abort(404)
        m.name = (request.form.get("name") or m.name).strip()
        m.role_label = request.form.get("role_label") or m.role_label
        m.user_id = _int(request.form.get("user_id"))
        m.panel_id = _int(request.form.get("panel_id"))
        m.is_manager = _bool(request.form.get("is_manager"))
        m.color = request.form.get("color") or m.color
        if "whatsapp" in request.form:
            m.whatsapp = _whats(request.form.get("whatsapp"))
        m.sort_order = _int(request.form.get("sort_order")) or m.sort_order
        m.active = _bool(request.form.get("active"))
        db.session.commit()
        log_audit(current_user.id, "membro_editado", "team_member", m.name)
        flash(f"Membro '{m.name}' atualizado.", "success")
        return _back("time")

    @app.route("/admin/member/<int:mid>/excluir", methods=["POST"])
    @admin_required
    def admin_member_delete(mid):
        from team.models import Activity, Indicator
        m = db.session.get(TeamMember, mid) or abort(404)
        n_assign = CompanyAssignment.query.filter_by(member_id=mid).count()
        n_act = Activity.query.filter_by(member_id=mid).count()
        if n_assign or n_act:
            # tem histórico -> não apaga; desvincula da carteira e INATIVA.
            # inativo some do painel do dia / indicadores / seletores, mas
            # continua no cadastro e nas atividades já concluídas.
            if n_assign:
                CompanyAssignment.query.filter_by(member_id=mid).update({"member_id": None})
            m.active = False
            db.session.commit()
            partes = []
            if n_act:
                partes.append(f"{n_act} atividade(s)")
            if n_assign:
                partes.append(f"{n_assign} empresa(s) na carteira")
            flash(f"'{m.name}' tem histórico ({', '.join(partes)}), então foi "
                  f"INATIVADO em vez de excluído — some do Painel do Dia e dos "
                  f"Indicadores, mas fica no cadastro e nas atividades concluídas. "
                  f"Para reativar, marque 'Ativo'.", "warning")
        else:
            name = m.name
            # sem histórico: exclusão definitiva (limpa painel pessoal órfão)
            Indicator.query.filter_by(member_id=mid).delete()
            db.session.delete(m)
            db.session.commit()
            flash(f"Membro '{name}' excluído definitivamente.", "success")
        log_audit(current_user.id, "membro_removido", "team_member", str(mid))
        return _back("time")

    # ==================================================================
    # TIME — CARTEIRA (CompanyAssignment)
    # ==================================================================
    def _apply_assignment(a, form):
        a.member_id = _int(form.get("member_id"))
        a.seat = _int(form.get("seat"))
        a.segment = (form.get("segment") or "").strip() or None
        a.flow = form.get("flow") or None
        a.responsibility = form.get("responsibility") or None
        a.deliverables = form.getlist("deliverables")
        a.load_real = _int(form.get("load_real")) or 0
        a.load_ideal = _int(form.get("load_ideal")) or 0
        a.production = _int(form.get("production")) or 0
        a.note = (form.get("note") or "").strip() or None

    @app.route("/admin/assignment", methods=["POST"])
    @admin_required
    def admin_assignment_create():
        cid = _int(request.form.get("company_id"))
        if not cid:
            flash("Selecione a empresa.", "danger")
            return _back("carteira")
        if CompanyAssignment.query.filter_by(company_id=cid).first():
            flash("Esta empresa já está na carteira.", "warning")
            return _back("carteira")
        a = CompanyAssignment(company_id=cid)
        _apply_assignment(a, request.form)
        a.cluster_id = _int(request.form.get("cluster_id"))
        db.session.add(a)
        db.session.flush()
        if a.cluster_id:
            _regra_cluster(a, None, None)     # sem pessoa escolhida: herda a do cluster
        db.session.commit()
        log_audit(current_user.id, "carteira_criada", "assignment", str(cid))
        flash(f"{a.company.name} incluída na carteira.", "success")
        return _back("carteira")

    @app.route("/admin/assignment/<int:aid>", methods=["POST"])
    @admin_required
    def admin_assignment_update(aid):
        a = db.session.get(CompanyAssignment, aid) or abort(404)
        membro_antes = a.member_id
        _apply_assignment(a, request.form)
        _regra_cluster(a, membro_antes, a.cluster_id)
        db.session.commit()
        log_audit(current_user.id, "carteira_editada", "assignment", str(aid))
        flash(f"Carteira de {a.company.name} atualizada.", "success")
        return _back("carteira")

    @app.route("/admin/carteira/salvar", methods=["POST"])
    @entidades_required
    def admin_carteira_salvar():
        """Salva a tabela inteira de uma vez.

        Antes cada linha era um formulario proprio: quem editava varias e
        clicava em 'Salvar' numa delas perdia as outras sem aviso.
        """
        alterados = 0
        permitidos = _ids_permitidos()
        for a in CompanyAssignment.query.all():
            if permitidos is not None and a.id not in permitidos:
                continue
            pref = f"a{a.id}_"
            if not any(k.startswith(pref) for k in request.form):
                continue
            antes = (a.member_id, a.seat, a.segment, a.flow, a.responsibility,
                     tuple(a.deliverables), a.load_real, a.load_ideal, a.cluster_id)
            membro_antes, cluster_antes = a.member_id, a.cluster_id
            if (pref + "cluster_id") in request.form:
                a.cluster_id = _int(request.form.get(pref + "cluster_id"))
                if a.cluster_id != cluster_antes:
                    a.cluster = db.session.get(Cluster, a.cluster_id) if a.cluster_id else None
            a.member_id = _int(request.form.get(pref + "member_id"))
            a.seat = _int(request.form.get(pref + "seat"))
            a.segment = (request.form.get(pref + "segment") or "").strip() or None
            a.flow = request.form.get(pref + "flow") or None
            a.responsibility = request.form.get(pref + "responsibility") or None
            a.deliverables = request.form.getlist(pref + "deliverables")
            a.load_real = _int(request.form.get(pref + "load_real")) or 0
            a.load_ideal = _int(request.form.get(pref + "load_ideal")) or 0
            _regra_cluster(a, membro_antes, cluster_antes)
            alterados += _salva_contatos(a, pref)
            depois = (a.member_id, a.seat, a.segment, a.flow, a.responsibility,
                      tuple(a.deliverables), a.load_real, a.load_ideal, a.cluster_id)
            if antes != depois:
                alterados += 1
        db.session.commit()
        log_audit(current_user.id, "carteira_lote_salva", "assignment",
                  f"{alterados} alteradas")
        flash(f"{alterados} linha(s) da carteira salva(s)." if alterados
              else "Nenhuma alteração para salvar.", "success" if alterados else "info")
        return _back("carteira")

    @app.route("/admin/carteira/<int:aid>/contato", methods=["POST"])
    @entidades_required
    def admin_carteira_contato_incluir(aid):
        """Inclui responsável(is) da empresa sem recarregar a tela (botão 'Incluir')."""
        import re
        from team.models_workflow import CompanyContact
        a = db.session.get(CompanyAssignment, aid)
        if not a:
            return jsonify(ok=False, erro="Entidade não encontrada."), 404
        permitidos = _ids_permitidos()
        if permitidos is not None and a.id not in permitidos:
            return jsonify(ok=False, erro="Sem permissão para esta entidade."), 403
        nome = (request.form.get("nome") or "").strip()[:120] or None
        brutos = [x for x in re.split(r"[;,\s]+", request.form.get("email") or "") if x]
        if not brutos:
            return jsonify(ok=False, erro="Informe o e-mail."), 400
        ruins = [x for x in brutos if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", x)]
        if ruins:
            return jsonify(ok=False, erro="E-mail inválido: " + ", ".join(ruins)), 400
        ja = {(ct.email or "").lower() for ct in a.company.contatos}
        novos = []
        for e in brutos:
            if e.lower() in ja:
                continue
            ja.add(e.lower())
            ct = CompanyContact(company_id=a.company_id, email=e[:160], name=nome if len(brutos) == 1 else None)
            db.session.add(ct)
            novos.append(ct)
        db.session.commit()
        if not novos:
            return jsonify(ok=False, erro="Este e-mail já está na lista."), 409
        log_audit(current_user.id, "contato_empresa_incluido", "company", str(a.company_id))
        return jsonify(ok=True, contatos=[{"id": c.id, "nome": c.name or "", "email": c.email} for c in novos])

    @app.route("/admin/carteira/contato/<int:ctid>/remover", methods=["POST"])
    @entidades_required
    def admin_carteira_contato_remover(ctid):
        """Remove um responsável da empresa sem recarregar a tela."""
        from team.models_workflow import CompanyContact
        ct = db.session.get(CompanyContact, ctid)
        if not ct:
            return jsonify(ok=False, erro="Responsável não encontrado."), 404
        empresa = ct.company_id
        db.session.delete(ct)
        db.session.commit()
        log_audit(current_user.id, "contato_empresa_removido", "company", str(empresa))
        return jsonify(ok=True)

    def _salva_contatos(a, pref):
        """Contatos da empresa (quem recebe o aviso de prazo) — ficam no cadastro dela."""
        from team.models_workflow import CompanyContact
        if (pref + "ct_presente") not in request.form:
            return 0
        c, n = a.company, 0
        g = request.form.get(pref + "grupo_report") or None
        if g in ("consolidado", "demais", None) and (c.grupo_report or None) != g:
            c.grupo_report, n = g, n + 1
        avisar = (pref + "avisar") in request.form
        if bool(c.avisar_prazo) != avisar:
            c.avisar_prazo, n = avisar, n + 1
        for ct in list(c.contatos):
            campo = f"{pref}ct{ct.id}_email"
            if campo not in request.form:
                continue
            email = (request.form.get(campo) or "").strip()
            if not email or request.form.get(f"{pref}ct{ct.id}_excluir") == "1":
                db.session.delete(ct)
                n += 1
                continue
            nome = (request.form.get(f"{pref}ct{ct.id}_nome") or "").strip() or None
            if (ct.email, ct.name) != (email[:160], (nome[:120] if nome else None)):
                ct.email, ct.name = email[:160], (nome[:120] if nome else None)
                n += 1
        import re
        brutos = [x for x in re.split(r"[;,\s]+", request.form.get(f"{pref}novo_email") or "") if x]
        nome_novo = (request.form.get(f"{pref}novo_nome") or "").strip()[:120] or None
        for novo in brutos:
            if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", novo):
                db.session.add(CompanyContact(
                    company_id=c.id, email=novo[:160],
                    name=nome_novo if len(brutos) == 1 else None))
                n += 1
            else:
                flash(f"E-mail inválido em {c.name}: {novo}", "danger")
        return n

    def _regra_cluster(a, membro_antes, cluster_antes):
        """Trocou só o cluster -> assume a pessoa do cluster novo.
        Escolheu pessoa diferente da do cluster -> vira exceção (não é sobrescrita)."""
        cl = a.cluster
        if a.member_id != membro_antes:                  # pessoa escolhida à mão
            a.member_excecao = bool(cl and cl.member_id and a.member_id != cl.member_id)
        elif a.cluster_id != cluster_antes:              # só trocou o cluster
            a.member_excecao = False
            a.segue_cluster()

    # ==================================================================
    # CLUSTERS — agrupam entidades para atribuir pessoas em bloco
    # ==================================================================
    @app.route("/admin/cluster", methods=["POST"])
    @admin_required
    def admin_cluster_create():
        nome = (request.form.get("name") or "").strip()[:120]
        if not nome:
            flash("Informe o nome do cluster.", "danger")
            return _back("carteira")
        if Cluster.query.filter(db.func.lower(Cluster.name) == nome.lower()).first():
            flash("Já existe um cluster com esse nome.", "warning")
            return _back("carteira")
        ult = db.session.query(db.func.max(Cluster.sort_order)).scalar() or 0
        cl = Cluster(name=nome, sort_order=ult + 1,
                     member_id=_int(request.form.get("member_id")))
        db.session.add(cl)
        db.session.commit()
        log_audit(current_user.id, "cluster_criado", "cluster", str(cl.id))
        flash(f"Cluster “{cl.name}” criado. Mova as entidades para ele na tabela abaixo.",
              "success")
        return _back("carteira")

    @app.route("/admin/clusters/salvar", methods=["POST"])
    @admin_required
    def admin_clusters_salvar():
        """Nome, ordem e responsável de todos os clusters de uma vez. Trocar o
        responsável repassa a pessoa às entidades do cluster (menos as exceções)."""
        alterados, repassadas, nomes = 0, 0, set()
        for cl in Cluster.query.order_by(Cluster.sort_order).all():
            pref = f"c{cl.id}_"
            if (pref + "name") not in request.form:
                continue
            nome = (request.form.get(pref + "name") or "").strip()[:120] or cl.name
            if nome.lower() in nomes:
                db.session.rollback()
                flash(f"Nome repetido: “{nome}”. Cada cluster precisa de um nome diferente.",
                      "danger")
                return _back("carteira")
            nomes.add(nome.lower())
            ordem = _int(request.form.get(pref + "sort_order"))
            membro = _int(request.form.get(pref + "member_id"))
            antes = (cl.name, cl.sort_order, cl.member_id)
            cl.name = nome
            if ordem is not None:
                cl.sort_order = ordem
            if membro != cl.member_id:
                cl.member_id = membro
                for a in cl.assignments:
                    if a.member_excecao:
                        if a.member_id == membro:          # exceção deixou de ser
                            a.member_excecao = False
                    elif membro and a.member_id != membro:
                        a.member_id = membro
                        repassadas += 1
            if antes != (cl.name, cl.sort_order, cl.member_id):
                alterados += 1
        db.session.commit()
        log_audit(current_user.id, "clusters_salvos", "cluster",
                  f"{alterados} alterados, {repassadas} entidades")
        if alterados:
            msg = f"{alterados} cluster(s) salvo(s)."
            if repassadas:
                msg += f" Responsável repassado a {repassadas} entidade(s)."
            flash(msg, "success")
        else:
            flash("Nenhuma alteração nos clusters.", "info")
        return _back("carteira")

    @app.route("/admin/cluster/<int:cid>/excluir", methods=["POST"])
    @admin_required
    def admin_cluster_delete(cid):
        cl = db.session.get(Cluster, cid) or abort(404)
        if cl.assignments:
            flash(f"“{cl.name}” ainda tem {len(cl.assignments)} entidade(s). "
                  "Mova-as para outro cluster antes de excluir.", "warning")
            return _back("carteira")
        nome = cl.name
        db.session.delete(cl)
        db.session.commit()
        log_audit(current_user.id, "cluster_excluido", "cluster", str(cid))
        flash(f"Cluster “{nome}” excluído.", "success")
        return _back("carteira")

    # ==================================================================
    # SALVAR EM LOTE — membros, empresas, usuários (um botão por tabela;
    # só as linhas marcadas como alteradas pela tela são gravadas)
    # ==================================================================
    def _linhas_alteradas(letra, modelo):
        ids = [int(k[len(letra):-len("_mudou")]) for k, v in request.form.items()
               if k.startswith(letra) and k.endswith("_mudou") and v == "1"
               and k[len(letra):-len("_mudou")].isdigit()]
        return [(o, (lambda o: lambda k, d=None: request.form.get(f"{letra}{o.id}_{k}", d))(o))
                for o in (db.session.get(modelo, i) for i in ids) if o]

    def _fecha_lote(ok, erros, rotulo, tab):
        if erros:
            db.session.rollback()
            for e in erros:
                flash(e, "danger")
            flash("Nada foi salvo — corrija e salve de novo.", "warning")
            return _back(tab)
        db.session.commit()
        log_audit(current_user.id, f"{rotulo}_lote", rotulo, f"{ok} alterados")
        flash(f"{ok} {rotulo}(s) salvo(s)." if ok else "Nenhuma alteração para salvar.",
              "success" if ok else "info")
        return _back(tab)

    @app.route("/admin/membros/salvar", methods=["POST"])
    @admin_required
    def admin_membros_salvar():
        n, erros = 0, []
        for m, g in _linhas_alteradas("m", TeamMember):
            nome = (g("name") or "").strip()
            if not nome:
                erros.append("Membro sem nome."); continue
            m.name = nome
            m.user_id = _int(g("user_id"))
            m.panel_id = _int(g("panel_id"))
            m.is_manager = _bool(g("is_manager"))
            m.whatsapp = _whats(g("whatsapp"))
            m.active = _bool(g("active"))
            n += 1
        return _fecha_lote(n, erros, "membro", "time")

    @app.route("/admin/empresas/salvar", methods=["POST"])
    @admin_required
    def admin_empresas_salvar():
        n, erros = 0, []
        linhas = _linhas_alteradas("e", Company)
        for c, g in linhas:
            code = (g("code") or c.code).strip().upper()
            c.code = code
            c.name = (g("name") or c.name).strip()
            c.canonical_label = c.name
            c.active = _bool(g("active"))
            n += 1
        cods = [x.code for x, _ in linhas]
        with db.session.no_autoflush:
            outros = {c.code for c in Company.query.with_entities(Company.id, Company.code)
                      .filter(~Company.id.in_([x.id for x, _ in linhas] or [0]))}
        for cod in sorted({x for x in cods if cods.count(x) > 1 or x in outros}):
            erros.append(f"O código {cod} ficou repetido em mais de uma empresa.")
        return _fecha_lote(n, erros, "empresa", "org")

    @app.route("/admin/usuarios/salvar", methods=["POST"])
    @usuarios_required
    def admin_usuarios_salvar():
        n, erros = 0, []
        linhas = _linhas_alteradas("u", User)
        for u, g in linhas:
            email = (g("email") or u.email).strip().lower()
            role = g("role") or u.role
            active = _bool(g("active"))
            if u.id == current_user.id and (role not in ("admin", "controladoria", "lideranca") or not active):
                erros.append("Você não pode rebaixar nem inativar o próprio usuário."); continue
            u.email = email
            u.display_name = (g("display_name") or u.display_name).strip()
            u.role = role
            u.company_id = _int(g("company_id"))
            u.active = active
            n += 1
        mudados = [x for x, _ in linhas]
        mails = [x.email for x in mudados]
        with db.session.no_autoflush:
            outros = {r.email for r in User.query.with_entities(User.id, User.email)
                      .filter(~User.id.in_([x.id for x in mudados] or [0]))}
        for e in sorted({x for x in mails if mails.count(x) > 1 or x in outros}):
            erros.append(f"O e-mail {e} ficou repetido em mais de um usuário.")
        return _fecha_lote(n, erros, "usuário", "usuarios")

    @app.route("/admin/paineis/salvar", methods=["POST"])
    @admin_required
    def admin_paineis_salvar():
        n, erros = 0, []
        for p, g in _linhas_alteradas("p", Panel):
            p.name = (g("name") or p.name).strip()
            p.kind = g("kind") or p.kind
            p.owner_member_id = _int(g("owner_member_id")) if p.kind == "pessoal" else None
            p.active = _bool(g("active"))
            n += 1
        return _fecha_lote(n, erros, "painel", "time")

    @app.route("/admin/segmentos/salvar", methods=["POST"])
    @admin_required
    def admin_segmentos_salvar():
        n, erros, renomes = 0, [], []
        linhas = _linhas_alteradas("s", Segment)
        for seg, g in linhas:
            novo = (g("name") or seg.name).strip()
            if novo != seg.name:
                renomes.append((seg.name, novo))
            seg.name = novo
            seg.active = _bool(g("active"))
            seg.sort_order = _int(g("sort_order")) or seg.sort_order
            du = _int(g("prazo_du"))
            if du is not None:
                if not 1 <= du <= 23:
                    erros.append(f"Prazo de “{novo}” fora do intervalo (1 a 23 dias úteis).")
                seg.prazo_du = du
            n += 1
        with db.session.no_autoflush:
            outros = {r.name.lower() for r in Segment.query.with_entities(Segment.id, Segment.name)
                      .filter(~Segment.id.in_([x.id for x, _ in linhas] or [0]))}
        nomes = [x.name.lower() for x, _ in linhas]
        for nm in sorted({x for x in nomes if nomes.count(x) > 1 or x in outros}):
            erros.append(f"Segmento repetido: “{nm}”.")
        if not erros:                    # renomear propaga para as entidades
            for antigo, novo in renomes:
                CompanyAssignment.query.filter_by(segment=antigo).update({"segment": novo})
        return _fecha_lote(n, erros, "segmento", "org")

    @app.route("/admin/entidades/pdf")
    @entidades_required
    def admin_entidades_pdf():
        """Relatório de impressão (A4) da distribuição: cluster > segmento > entidade.
        Abre a janela de impressão do navegador — 'Salvar como PDF'."""
        import fuso
        clusters = Cluster.query.order_by(Cluster.sort_order, Cluster.name).all()
        ordem = {c.id: i for i, c in enumerate(clusters)}
        permitidos = _ids_permitidos()
        linhas = sorted((a for a in CompanyAssignment.query.join(Company).all()
                         if permitidos is None or a.id in permitidos),
                        key=lambda a: (ordem.get(a.cluster_id, 10**6),
                                       (a.segment or "~").lower(), a.company.name.lower()))
        grupos = []                          # [(cluster|None, [(segmento, [linhas])])]
        for a in linhas:
            if not grupos or grupos[-1][0] is not a.cluster:
                grupos.append((a.cluster, []))
            segs = grupos[-1][1]
            if not segs or segs[-1][0] != (a.segment or "Sem segmento"):
                segs.append((a.segment or "Sem segmento", []))
            segs[-1][1].append(a)
        por_pessoa = {}
        for a in linhas:
            nome = a.member.name if a.member else "A definir"
            por_pessoa[nome] = por_pessoa.get(nome, 0) + 1
        return render_template("admin_entidades_pdf.html", grupos=grupos,
                               total=len(linhas), deliverables=DELIVERABLES,
                               por_pessoa=sorted(por_pessoa.items(), key=lambda x: x[0].lower()),
                               gerado=fuso.agora(), autor=current_user.display_name)

    @app.route("/admin/carteira/mover", methods=["POST"])
    @entidades_required
    def admin_carteira_mover():
        """Move as entidades marcadas para um cluster ("0" = sem cluster)."""
        destino = request.form.get("destino")
        ids = [i for i in (_int(x) for x in request.form.getlist("sel")) if i]
        permitidos = _ids_permitidos()
        if permitidos is not None:
            ids = [i for i in ids if i in permitidos]
        if not ids or destino in (None, ""):
            flash("Marque as entidades e escolha o cluster de destino.", "warning")
            return _back("carteira")
        cl = None
        if destino != "0":
            cl = db.session.get(Cluster, _int(destino)) or abort(404)
        n = 0
        for a in CompanyAssignment.query.filter(CompanyAssignment.id.in_(ids)).all():
            if a.cluster_id == (cl.id if cl else None):
                continue
            a.cluster = cl
            a.member_excecao = False
            a.segue_cluster()
            n += 1
        db.session.commit()
        log_audit(current_user.id, "carteira_movida", "cluster", f"{n} -> {destino}")
        flash(f"{n} entidade(s) movida(s) para “{cl.name if cl else 'sem cluster'}”.",
              "success")
        return _back("carteira")

    @app.route("/admin/assignment/<int:aid>/excluir", methods=["POST"])
    @entidades_required
    def admin_assignment_delete(aid):
        a = db.session.get(CompanyAssignment, aid) or abort(404)
        permitidos = _ids_permitidos()
        if permitidos is not None and a.id not in permitidos:
            abort(403)
        nome = a.company.name
        db.session.delete(a)
        db.session.commit()
        log_audit(current_user.id, "carteira_removida", "assignment", str(aid))
        flash(f"{nome} removida da carteira.", "success")
        return _back("carteira")

    @app.route("/admin/assignment/criar-faltantes", methods=["POST"])
    @admin_required
    def admin_assignment_fill():
        """Cria a linha de carteira para toda empresa ativa que ainda nao tem.

        Fecha o furo: empresa criada no admin passa a aparecer na carteira do time.
        """
        assigned = {a.company_id for a in CompanyAssignment.query.all()}
        n = 0
        for c in Company.query.filter_by(active=True).all():
            if c.id not in assigned:
                db.session.add(CompanyAssignment(company_id=c.id, load_ideal=4))
                n += 1
        db.session.commit()
        log_audit(current_user.id, "carteira_faltantes", "assignment", str(n))
        flash(f"{n} empresa(s) incluída(s) na carteira (sem responsável definido).",
              "success")
        return _back("carteira")

    # ==================================================================
    # ORGANIZACAO — EMPRESAS
    # ==================================================================
    @app.route("/admin/company", methods=["POST"])
    @admin_required
    def admin_company_create():
        code = (request.form.get("code") or "").strip().upper()
        name = (request.form.get("name") or "").strip()
        if not code or not name:
            flash("Código e nome são obrigatórios.", "danger")
            return _back("org")
        if Company.query.filter_by(code=code).first():
            flash(f"Já existe empresa com o código {code}.", "warning")
            return _back("org")
        c = Company(code=code, name=name, canonical_label=name, active=True)
        db.session.add(c)
        db.session.commit()
        # ja entra na carteira do time (evita empresa "invisivel" para o time)
        if _bool(request.form.get("add_to_carteira")):
            db.session.add(CompanyAssignment(company_id=c.id, load_ideal=4))
            db.session.commit()
        log_audit(current_user.id, "empresa_criada", "company", code)
        flash(f"Empresa '{name}' cadastrada.", "success")
        return _back("org")

    @app.route("/admin/company/<int:cid>", methods=["POST"])
    @admin_required
    def admin_company_update(cid):
        c = db.session.get(Company, cid) or abort(404)
        code = (request.form.get("code") or c.code).strip().upper()
        dup = Company.query.filter(Company.code == code, Company.id != cid).first()
        if dup:
            flash(f"O código {code} já pertence a outra empresa.", "danger")
            return _back("org")
        c.code = code
        c.name = (request.form.get("name") or c.name).strip()
        c.canonical_label = c.name
        c.active = _bool(request.form.get("active"))
        db.session.commit()
        log_audit(current_user.id, "empresa_editada", "company", c.code)
        flash(f"Empresa '{c.name}' atualizada.", "success")
        return _back("org")

    @app.route("/admin/company/<int:cid>/excluir", methods=["POST"])
    @admin_required
    def admin_company_delete(cid):
        """Exclui a empresa. Se ela já aparece em algum histórico (atividades,
        atas, cronograma, envios antigos), só inativa — apagar quebraria o histórico."""
        from sqlalchemy import text
        from team.models import Activity, ClosingTemplateItem
        c = db.session.get(Company, cid) or abort(404)
        usos = []
        n = Activity.query.filter_by(company_id=cid).count()
        if n:
            usos.append(f"{n} atividade(s)")
        n = sum(1 for it in ClosingTemplateItem.query.all()
                if it.company_id == cid or cid in (it.company_ids or []))
        if n:
            usos.append(f"{n} item(ns) do cronograma")
        for tabela, cols, rotulo in (("atas_reuniao", ["company_id"], "ata(s)"),
                                     ("submissions", ["company_id"], "envio(s) antigo(s)"),
                                     ("ic_declarations", ["reporter_id", "counterparty_id"], "declaração(ões) intercompany"),
                                     ("ic_pendencies", ["company_a_id", "company_b_id"], "pendência(s) intercompany")):
            try:
                cond = " OR ".join(f"{x} = :c" for x in cols)
                n = db.session.execute(text(f"SELECT COUNT(*) FROM {tabela} WHERE {cond}"),
                                       {"c": cid}).scalar()
            except Exception:
                db.session.rollback()
                n = 0
            if n:
                usos.append(f"{n} {rotulo}")
        nome = c.name
        if usos:
            c.active = False
            db.session.commit()
            flash(f"“{nome}” aparece em {', '.join(usos)} — foi inativada em vez de excluída.",
                  "warning")
        else:
            CompanyAssignment.query.filter_by(company_id=cid).delete()
            User.query.filter_by(company_id=cid).update({"company_id": None, "active": False})
            db.session.delete(c)
            db.session.commit()
            flash(f"Empresa “{nome}” excluída.", "success")
        log_audit(current_user.id, "empresa_removida", "company", str(cid))
        return _back("org")

    # ==================================================================
    # ORGANIZACAO — USUARIOS
    # ==================================================================
    @app.route("/admin/user", methods=["POST"])
    @usuarios_required
    def admin_user_create():
        email = (request.form.get("email") or "").strip().lower()
        name = (request.form.get("display_name") or "").strip()
        role = request.form.get("role") or "empresa"
        if not email or not name:
            flash("Nome e e-mail são obrigatórios.", "danger")
            return _back("usuarios")
        if User.query.filter_by(email=email).first():
            flash(f"Já existe usuário com o e-mail {email}.", "warning")
            return _back("usuarios")
        import espacos
        if espacos.email_em_uso(email, exceto_slug=espacos.atual()):
            flash(f"O e-mail {email} já está cadastrado em outro espaço do portal.", "warning")
            return _back("usuarios")
        pw = request.form.get("password") or DEFAULT_PASSWORD
        u = User(email=email, display_name=name, role=role,
                 company_id=_int(request.form.get("company_id")),
                 must_change_password=True, active=True)
        u.set_password(pw)
        db.session.add(u)
        db.session.commit()
        log_audit(current_user.id, "usuario_criado", "user", email)
        flash(f"Usuário {email} criado (senha inicial: {pw}).", "success")
        return _back("usuarios")

    @app.route("/admin/user/<int:uid>", methods=["POST"])
    @usuarios_required
    def admin_user_update(uid):
        u = db.session.get(User, uid) or abort(404)
        email = (request.form.get("email") or u.email).strip().lower()
        dup = User.query.filter(User.email == email, User.id != uid).first()
        if dup:
            flash(f"O e-mail {email} já pertence a outro usuário.", "danger")
            return _back("usuarios")
        import espacos
        if email != (u.email or "").lower() and espacos.email_em_uso(email, exceto_slug=espacos.atual()):
            flash(f"O e-mail {email} já está cadastrado em outro espaço do portal.", "danger")
            return _back("usuarios")
        # nao permite remover o proprio acesso de admin (evita lockout)
        new_role = request.form.get("role") or u.role
        if u.id == current_user.id and new_role not in ("admin", "controladoria", "lideranca"):
            flash("Você não pode rebaixar o próprio perfil.", "danger")
            return _back("usuarios")
        u.email = email
        u.display_name = (request.form.get("display_name") or u.display_name).strip()
        u.role = new_role
        u.company_id = _int(request.form.get("company_id"))
        active = _bool(request.form.get("active"))
        if u.id == current_user.id and not active:
            flash("Você não pode inativar o próprio usuário.", "danger")
            return _back("usuarios")
        u.active = active
        db.session.commit()
        log_audit(current_user.id, "usuario_editado", "user", u.email)
        flash(f"Usuário {u.email} atualizado.", "success")
        return _back("usuarios")

    @app.route("/admin/user/<int:uid>/senha", methods=["POST"])
    @usuarios_required
    def admin_user_reset_password(uid):
        u = db.session.get(User, uid) or abort(404)
        pw = request.form.get("password") or DEFAULT_PASSWORD
        u.set_password(pw)
        u.must_change_password = True
        db.session.commit()
        log_audit(current_user.id, "senha_resetada", "user", u.email)
        flash(f"Senha de {u.email} redefinida para '{pw}' (troca no próximo acesso).",
              "success")
        return _back("usuarios")

    # ==================================================================
    # PAINEIS (cadastro: pessoal ou de equipe)
    # ==================================================================
    @app.route("/admin/painel", methods=["POST"])
    @admin_required
    def admin_painel_create():
        nome = (request.form.get("name") or "").strip()
        if not nome:
            flash("Informe o nome do painel.", "danger")
            return _back("time")
        kind = request.form.get("kind") or "pessoal"
        owner = _int(request.form.get("owner_member_id")) if kind == "pessoal" else None
        maior = db.session.query(db.func.max(Panel.sort_order)).scalar() or 100
        db.session.add(Panel(name=nome, kind=kind, owner_member_id=owner,
                             color=request.form.get("color") or "#1d5da8",
                             sort_order=maior + 1))
        db.session.commit()
        log_audit(current_user.id, "painel_criado", "panel", nome)
        flash(f"Painel “{nome}” criado.", "success")
        return _back("time")

    @app.route("/admin/painel/<int:pid>", methods=["POST"])
    @admin_required
    def admin_painel_update(pid):
        p = db.session.get(Panel, pid) or abort(404)
        p.name = (request.form.get("name") or p.name).strip()
        p.kind = request.form.get("kind") or p.kind
        p.owner_member_id = (_int(request.form.get("owner_member_id"))
                             if p.kind == "pessoal" else None)
        p.color = request.form.get("color") or p.color
        p.active = _bool(request.form.get("active"))
        p.sort_order = _int(request.form.get("sort_order")) or p.sort_order
        db.session.commit()
        log_audit(current_user.id, "painel_editado", "panel", p.name)
        flash(f"Painel “{p.name}” atualizado.", "success")
        return _back("time")

    @app.route("/admin/painel/<int:pid>/excluir", methods=["POST"])
    @admin_required
    def admin_painel_delete(pid):
        p = db.session.get(Panel, pid) or abort(404)
        n_seg = TeamMember.query.filter_by(panel_id=pid).count()
        n_ind = Indicator.query.filter_by(panel_id=pid).count()
        if n_seg or n_ind:
            p.active = False
            db.session.commit()
            flash(f"“{p.name}” está em uso ({n_seg} membro[s], {n_ind} meta[s]) — "
                  f"foi inativado em vez de excluído.", "warning")
        else:
            nome = p.name
            db.session.delete(p)
            db.session.commit()
            flash(f"Painel “{nome}” excluído.", "success")
        return _back("time")

    # ==================================================================
    # SEGMENTOS (cadastro editavel)
    # ==================================================================
    @app.route("/admin/segmento", methods=["POST"])
    @admin_required
    def admin_segmento_create():
        nome = (request.form.get("name") or "").strip()
        if not nome:
            flash("Informe o nome do segmento.", "danger")
            return _back("org")
        if Segment.query.filter(db.func.lower(Segment.name) == nome.lower()).first():
            flash("Esse segmento já existe.", "warning")
            return _back("org")
        maior = db.session.query(db.func.max(Segment.sort_order)).scalar() or 100
        db.session.add(Segment(name=nome, sort_order=maior + 1))
        db.session.commit()
        log_audit(current_user.id, "segmento_criado", "segment", nome)
        flash(f"Segmento “{nome}” cadastrado.", "success")
        return _back("org")

    @app.route("/admin/segmento/<int:sid>", methods=["POST"])
    @admin_required
    def admin_segmento_update(sid):
        seg = db.session.get(Segment, sid) or abort(404)
        novo = (request.form.get("name") or seg.name).strip()
        dup = Segment.query.filter(db.func.lower(Segment.name) == novo.lower(),
                                   Segment.id != sid).first()
        if dup:
            flash("Já existe outro segmento com esse nome.", "danger")
            return _back("org")
        antigo = seg.name
        seg.name = novo
        seg.active = _bool(request.form.get("active"))
        seg.sort_order = _int(request.form.get("sort_order")) or seg.sort_order
        # renomear propaga para as entidades que usavam o valor antigo
        if antigo != novo:
            CompanyAssignment.query.filter_by(segment=antigo).update(
                {"segment": novo})
        db.session.commit()
        log_audit(current_user.id, "segmento_editado", "segment", novo)
        flash(f"Segmento atualizado para “{novo}”.", "success")
        return _back("org")

    @app.route("/admin/segmento/<int:sid>/excluir", methods=["POST"])
    @admin_required
    def admin_segmento_delete(sid):
        seg = db.session.get(Segment, sid) or abort(404)
        em_uso = CompanyAssignment.query.filter_by(segment=seg.name).count()
        if em_uso:
            seg.active = False
            db.session.commit()
            flash(f"“{seg.name}” está em uso por {em_uso} entidade(s) — foi inativado "
                  f"em vez de excluído.", "warning")
        else:
            nome = seg.name
            db.session.delete(seg)
            db.session.commit()
            flash(f"Segmento “{nome}” excluído.", "success")
        return _back("org")

    # ==================================================================
    # SISTEMA (agendador, competencias)
    # ==================================================================
    @app.route("/admin/agendador", methods=["POST"])
    @admin_required
    def admin_scheduler():
        set_setting("scheduler_enabled",
                    "1" if _bool(request.form.get("scheduler_enabled")) else "0")
        if request.form.get("scheduler_hora"):
            from team import comunicacao
            comunicacao.salva_hora_envio(request.form.get("scheduler_hora"))
        dia = _int(request.form.get("digest_weekday"))
        if dia is not None and 0 <= dia <= 6:
            set_setting("digest_weekday", dia)
        log_audit(current_user.id, "agendador_config", "setting", "")
        flash("Configuração do agendador salva.", "success")
        return _back("sistema")

    @app.route("/admin/competencia", methods=["POST"])
    @admin_required
    def admin_competencia_create():
        from engine.calendar_br import deadline_for_competency
        year = _int(request.form.get("year"))
        month = _int(request.form.get("month"))
        if not year or not month or not (1 <= month <= 12):
            flash("Ano/mês inválidos.", "danger")
            return _back("sistema")
        if Competency.query.filter_by(year=year, month=month).first():
            flash("Essa competência já existe.", "warning")
            return _back("sistema")
        nth = int(get_setting("closing_nth_bday", "5") or 5)
        nth_cons = int(get_setting("closing_nth_bday_cons", "8") or 8)
        try:
            dl = deadline_for_competency(year, month, nth=nth)
        except Exception:
            dl = None
        try:
            dl_cons = deadline_for_competency(year, month, nth=nth_cons)
        except Exception:
            dl_cons = None
        db.session.add(Competency(year=year, month=month, deadline=dl,
                                  deadline_consolidado=dl_cons, status="aberta"))
        db.session.commit()
        flash("Competência criada.", "success")
        return _back("sistema")

    @app.route("/admin/competencia-atual", methods=["POST"])
    @admin_required
    def admin_competencia_atual():
        cid = _int(request.form.get("competencia_atual_id"))
        if cid and db.session.get(Competency, cid):
            set_setting("competencia_atual_id", cid)
            c = db.session.get(Competency, cid)
            flash(f"Competência atual definida: {c.label}.", "success")
        else:
            set_setting("competencia_atual_id", "")
            flash("Competência atual limpa (usa a aberta mais recente).", "info")
        return _back("sistema")

    @app.route("/admin/competencia/<int:cid>/prazos", methods=["POST"])
    @admin_required
    def admin_competencia_prazos(cid):
        """Os dois prazos do fechamento: empresas enviam / consolidado sai."""
        from datetime import date as _date
        c = db.session.get(Competency, cid) or abort(404)

        def _data(campo):
            v = (request.form.get(campo) or "").strip()
            if not v:
                return None
            try:
                return _date.fromisoformat(v)
            except ValueError:
                return "erro"

        emp, cons = _data("deadline"), _data("deadline_consolidado")
        if emp == "erro" or cons == "erro":
            flash("Data inválida.", "danger")
            return _back("sistema")
        if emp and cons and cons < emp:
            flash("O prazo do consolidado não pode ser antes do prazo das empresas.", "danger")
            return _back("sistema")
        c.deadline, c.deadline_consolidado = emp, cons
        db.session.commit()
        log_audit(current_user.id, "competencia_prazos", "competency", c.label)
        flash(f"Prazos de {c.label} salvos.", "success")
        return _back("sistema")

    @app.route("/admin/competencia/<int:cid>/status", methods=["POST"])
    @admin_required
    def admin_competencia_status(cid):
        c = db.session.get(Competency, cid) or abort(404)
        novo = (request.form.get("status") or "").strip()
        if novo in ("aberta", "fechada", "planejada"):
            c.status = novo
            c.closed_at = datetime.utcnow() if novo == "fechada" else None
            db.session.commit()
            flash(f"Competência {c.label} agora está {novo}.", "success")
        return _back("sistema")

    @app.route("/admin/agendador/rodar", methods=["POST"])
    @admin_required
    def admin_scheduler_run():
        import scheduler as sched
        res = sched.run_daily_tasks(app, force=True)
        if res.get("pulado"):
            flash("Hoje não é dia útil: o portal não envia avisos em fim de semana e feriado. O ciclo roda no próximo dia útil (e na véspera já avisa o que cairia nesses dias).", "info")
            return _back("sistema")
        flash(f"Tarefas executadas agora — resumo: "
              f"{'sim' if res.get('resumo') else 'não'}.", "success")
        return _back("sistema")
