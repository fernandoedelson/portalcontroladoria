# -*- coding: utf-8 -*-
"""Portal de Gestao da Controladoria J&F — aplicacao Flask (versao enxuta).

Somente o modulo de Gestao do Time (atividades, projetos, indicadores,
capacidade, ferias, carteira, alertas, atas, tarefas e notas). O modulo de
Consolidacao foi removido desta versao.
"""
import os
import fuso
fuso.ativa()                 # antes de tudo: o servidor roda em UTC
from datetime import datetime
from functools import wraps

from flask import (Flask, render_template, request, redirect, url_for, flash,
                   abort, jsonify, session)
from flask_login import (LoginManager, login_user, logout_user, login_required,
                         current_user)
from flask_wtf import CSRFProtect

from config import Config
from models import (db, User, Company, Notification, get_setting,
                    log_audit, notify, current_competency)

# Modulo de Gestao do Time — importa os modelos para que db.create_all()
# registre as tabelas, e as rotas para registro.
import team.models  # noqa: F401
import team.models_workflow  # noqa: F401
from team.models_workflow import ensure_segments_defaults, ensure_panels_defaults
from team.models import ensure_alert_defaults, ensure_clusters_defaults
from team.routes import register_team_routes
from admin_center import register_admin_routes
from workflow_routes import register_workflow_routes
import scheduler
import espacos
from icons import register_icons

login_manager = LoginManager()
csrf = CSRFProtect()


def _semeia_listas():
    from team import comunicacao
    return comunicacao.semeia_listas()


def create_app(config=Config):
    app = Flask(__name__)
    app.config.from_object(config)
    db.init_app(app)
    espacos.registra(app)           # escolhe o banco (principal ou espaço de trabalho) a cada requisição
    login_manager.init_app(app)
    # O token do formulário vale enquanto a sessão valer. O padrão era 1 hora: quem deixava a Fila do
    # dia aberta e clicava depois recebia "Bad Request — The CSRF token has expired".
    app.config["WTF_CSRF_TIME_LIMIT"] = None
    csrf.init_app(app)
    login_manager.login_view = "login"

    from flask_wtf.csrf import CSRFError

    @app.errorhandler(CSRFError)
    def _csrf_invalido(e):
        """Token ausente ou inválido (página muito antiga, sessão trocada): volta com um aviso claro,
        em vez da tela "Bad Request"."""
        from flask import flash, jsonify, redirect, request, url_for
        if request.headers.get("X-Requested-With") == "XMLHttpRequest" or request.is_json \
                or request.form.get("ajax"):
            return jsonify(ok=False, erro="sessao_expirada"), 400
        flash("A página ficou aberta por muito tempo e a ação não foi aceita. "
              "A tela foi atualizada: confira e tente de novo.", "warning")
        return redirect(request.referrer or url_for("index"))

    with app.app_context():
        db.create_all()
        _ensure_columns(app)
        try:                          # toda notificacao do sininho tambem vira push
            from team import push as _push
            _push.instala(app)
        except Exception as e:
            app.logger.warning("Push desativado: %s", e)
        for fn, nome in ((ensure_alert_defaults, "alertas"),
                         (ensure_segments_defaults, "segmentos"),
                         (ensure_panels_defaults, "paineis"),
                         (_semeia_listas, "listas de e-mail")):
            try:
                fn()
            except Exception as e:
                app.logger.warning("Nao foi possivel semear %s: %s", nome, e)
        try:                          # paineis/indicadores/carteira do app original (1x)
            from team import dados_iniciais
            r = dados_iniciais.aplica()
            if r:
                app.logger.info("Dados iniciais cadastrados: %s", r)
            for f in dados_iniciais.ajustes_unicos():
                app.logger.info("Ajuste de cadastro: %s", f)
            for f in dados_iniciais.atualiza_metas():
                app.logger.info("Metas 2026: %s", f)
            n = dados_iniciais.liga_catalogo()
            if n:
                app.logger.info("%s indicador(es) ligado(s) ao catálogo", n)
        except Exception as e:
            db.session.rollback()
            app.logger.warning("Nao foi possivel cadastrar os dados iniciais: %s", e)
        try:                          # depois da carteira existir
            ensure_clusters_defaults()
            from team.models import (ensure_macros, normaliza_prazos_cronograma,
                                     ensure_frequencia_indicadores,
                                     ensure_prazo_consolidado)
            ensure_frequencia_indicadores()
            n = ensure_prazo_consolidado()
            if n:
                app.logger.info("%s competência(s) ganharam o prazo do consolidado", n)
            ensure_macros()
            n = normaliza_prazos_cronograma()
            if n:
                app.logger.info("%s item(ns) do cronograma passaram a Nº dia útil", n)
        except Exception as e:
            db.session.rollback()
            app.logger.warning("Nao foi possivel semear os clusters: %s", e)

    with app.app_context():          # espaços de trabalho já existentes: estrutura em dia (colunas novas etc.)
        for _slug in espacos.slugs():
            try:
                espacos.prepara(app, _slug)
            except Exception as e:
                app.logger.warning("Nao foi possivel preparar o espaco %s: %s", _slug, e)

    register_icons(app)
    fuso.registra(app)       # filtros |local, |data_extenso, |dia_mes
    register_routes(app)
    register_team_routes(app)
    register_admin_routes(app)
    register_workflow_routes(app)
    from team.agenda_routes import register_agenda_routes
    register_agenda_routes(app)
    from espacos_routes import register_espacos_routes
    register_espacos_routes(app)
    scheduler.start(app)
    return app


# Colunas adicionadas depois da criacao do banco: (tabela, coluna, tipo SQL).
# create_all() nao altera tabelas existentes, entao acrescentamos aqui — so ADD
# COLUMN, nunca apaga nada (seguro para bancos com dados reais).
_COLUNAS_NOVAS = [
    ("team_members", "whatsapp", "VARCHAR(30)"),
    ("absences", "aviso_lideranca_em", "DATETIME"),
    ("digest_snapshots", "html", "TEXT"),
    ("user_notes", "ink_json", "TEXT"),
    ("user_notes", "ink_thumb", "TEXT"),
    ("personal_tasks", "remind_days", "INTEGER DEFAULT 0"),
    ("alert_channel_settings", "push", "BOOLEAN DEFAULT 1"),   # nasce ligado
    ("indicators", "weight", "FLOAT"),                          # peso (%) no painel
    ("indicators", "unit", "VARCHAR(30)"),
    ("indicators", "direction", "VARCHAR(10)"),
    ("indicators", "scale_min", "VARCHAR(30)"),
    ("indicators", "scale_obj", "VARCHAR(30)"),
    ("indicators", "scale_sup", "VARCHAR(30)"),
    ("closing_template_items", "company_ids_json", "TEXT"),   # várias empresas por item
    ("company_assignments", "cluster_id", "INTEGER"),
    ("company_assignments", "member_excecao", "BOOLEAN DEFAULT 0"),
    ("closing_template_items", "macro", "VARCHAR(30)"),
    ("segments", "prazo_du", "INTEGER DEFAULT 5"),
    ("activities", "nova_data", "DATE"),
    ("activities", "nova_data_motivo", "VARCHAR(240)"),
    ("activities", "nova_data_by", "INTEGER"),
    ("activities", "nova_data_at", "DATETIME"),
    ("indicator_defs", "frequencia", "VARCHAR(10) DEFAULT 'unica'"),
    ("competencies", "deadline_consolidado", "DATE"),
    ("companies", "avisar_prazo", "BOOLEAN DEFAULT 0"),
    ("companies", "grupo_report", "VARCHAR(20)"),
    ("agenda_janelas", "member_id", "INTEGER"),
    ("agenda_bloqueios", "member_id", "INTEGER"),
    ("agenda_reunioes", "member_id", "INTEGER"),
    ("agenda_links", "offset_du", "INTEGER"),
    ("agenda_links", "dia_fixo", "DATE"),
    ("agenda_links", "teste_email", "VARCHAR(160)"),
    ("agenda_reunioes", "teste", "BOOLEAN DEFAULT 0"),
    ("agenda_links", "copiar_lider", "BOOLEAN DEFAULT 0"),
    ("agenda_links", "local", "VARCHAR(300)"),
    ("agenda_links", "estende_ate", "DATE"),
    ("agenda_links", "duracao", "INTEGER"),
]


def _ensure_columns(app, engine=None):
    from sqlalchemy import inspect, text
    engine = engine or db.engine          # sem argumento: o banco principal
    insp = inspect(engine)
    for tabela, coluna, tipo in _COLUNAS_NOVAS:
        try:
            if tabela not in insp.get_table_names():
                continue
            existentes = {c["name"] for c in insp.get_columns(tabela)}
            if coluna not in existentes:
                with engine.begin() as conn:
                    conn.execute(text(f"ALTER TABLE {tabela} ADD COLUMN {coluna} {tipo}"))
                app.logger.info("Coluna %s.%s adicionada.", tabela, coluna)
        except Exception as e:
            app.logger.warning("Nao foi possivel migrar %s.%s: %s", tabela, coluna, e)


@login_manager.user_loader
def load_user(uid):
    return db.session.get(User, int(uid))


# --------------------------------------------------------------------------
# Decorators de perfil
# --------------------------------------------------------------------------
def controladoria_required(f):
    @wraps(f)
    @login_required
    def wrap(*a, **k):
        if not current_user.is_controladoria:
            abort(403)
        return f(*a, **k)
    return wrap


def admin_required(f):
    @wraps(f)
    @login_required
    def wrap(*a, **k):
        if not current_user.is_admin:
            abort(403)
        return f(*a, **k)
    return wrap


def consolidacao_ativa():
    """Mantida por compatibilidade dos templates; nesta versao e sempre False."""
    return False


def register_routes(app):

    @app.context_processor
    def inject_membros_alterar():
        def membros_ativos():
            from team.models import TeamMember
            return [{"id": m.id, "name": m.name} for m in
                    TeamMember.query.filter_by(active=True).order_by(TeamMember.name).all()]
        return {"membros_ativos": membros_ativos}

    @app.context_processor
    def inject_globals():
        unread = 0
        topo = None
        if current_user.is_authenticated:
            unread = Notification.query.filter_by(
                user_id=current_user.id, is_read=False).count()
            try:                      # competência e dia útil na barra do topo
                from models import current_competency
                from team.engine import posicao_fechamento
                c = current_competency()
                if c:
                    du_hoje, du_prazo = posicao_fechamento(c)
                    from team.models import Activity
                    pend = (Activity.query.filter_by(competency_id=c.id)
                            .filter(Activity.kind.in_(["fechamento", "recorrente"]))
                            .filter(Activity.status.in_(["pendente", "em_andamento", "bloqueada"]))
                            .count())
                    topo = {"label": c.label, "du_hoje": du_hoje, "du_prazo": du_prazo,
                            "prazo": c.deadline, "prazo_cons": c.deadline_consolidado,
                            "pendentes": pend,
                            "vencido": bool(c.deadline and fuso.hoje() > c.deadline and pend)}
            except Exception:
                topo = None
            try:                      # selo de atrasadas no ícone "Hoje" (celular)
                if current_user.is_team:
                    from team.models import Activity, TeamMember
                    q = Activity.query.filter(
                        Activity.status.in_(["pendente", "em_andamento", "bloqueada"]),
                        Activity.due_date < fuso.hoje(),
                        db.or_(Activity.due_provisional.is_(False),
                               Activity.due_provisional.is_(None)))
                    if not current_user.is_controladoria:
                        m = TeamMember.query.filter_by(user_id=current_user.id).first()
                        q = q.filter(Activity.member_id == (m.id if m else -1))
                    n_atr = q.count()
                else:
                    n_atr = 0
            except Exception:
                n_atr = 0
        else:
            n_atr = 0
        return {"APP_NAME": Config.APP_NAME, "ORG": Config.ORG,
                "unread_notifications": unread, "app_version": "1.9.0",
                "consolidacao_ativa": False, "now": fuso.agora(), "topo": topo,
                "n_atrasadas_topo": n_atr,
                "pele": os.environ.get("PORTAL_PELE", "1") != "0"}

    # ---------------- Auth ----------------
    @app.route("/login", methods=["GET", "POST"])
    def login():
        if current_user.is_authenticated:
            return redirect(url_for("index"))
        if request.method == "POST":
            email = (request.form.get("email") or "").strip().lower()
            pw = request.form.get("password") or ""
            ws = espacos.espaco_do_email(email)      # None = portal principal; senão, o espaço dessa pessoa
            espacos.definir(ws)
            user = User.query.filter_by(email=email).first()
            if user and user.active and user.check_password(pw):
                session.pop("ws", None)
                session.pop("ws_id", None)
                if ws:
                    session["ws"] = ws
                    session["ws_id"] = espacos.espaco_id(ws)
                login_user(user)
                user.last_login = datetime.utcnow()
                db.session.commit()
                log_audit(user.id, "login", "user", email)
                if user.must_change_password:
                    return redirect(url_for("change_password"))
                return redirect(url_for("index"))
            flash("Credenciais invalidas ou usuario inativo.", "danger")
        return render_template("login.html")

    @app.route("/logout")
    @login_required
    def logout():
        log_audit(current_user.id, "logout", "user", current_user.email)
        logout_user()
        session.pop("ws", None)
        return redirect(url_for("login"))

    @app.route("/change-password", methods=["GET", "POST"])
    @login_required
    def change_password():
        if request.method == "POST":
            cur = request.form.get("current") or ""
            new = request.form.get("new") or ""
            conf = request.form.get("confirm") or ""
            if not current_user.check_password(cur):
                flash("Senha atual incorreta.", "danger")
            elif len(new) < 8:
                flash("A nova senha deve ter ao menos 8 caracteres.", "danger")
            elif new != conf:
                flash("A confirmacao nao confere.", "danger")
            else:
                current_user.set_password(new)
                current_user.must_change_password = False
                db.session.commit()
                flash("Senha alterada com sucesso.", "success")
                return redirect(url_for("index"))
        return render_template("change_password.html")

    # ---------------- Home ----------------
    @app.route("/")
    @login_required
    def index():
        if current_user.is_team:
            return redirect(url_for("team_hoje"))
        abort(403)

    @app.route("/ajuda")
    @login_required
    def ajuda():
        return render_template("ajuda.html")

    # ---------------- App instalavel (PWA) ----------------
    @app.route("/manifest.webmanifest")
    def manifest():
        dados = {
            "name": "Gestão Controladoria J&F S.A.",
            "short_name": "Controladoria",
            "description": "Gestão da área de Controladoria da J&F",
            "id": "/",
            "start_url": "/",
            "scope": "/",
            "display": "standalone",
            "background_color": "#16324f",
            "theme_color": "#16324f",
            "lang": "pt-BR",
            "icons": [
                {"src": "/static/icons/icon-192.png?v=4", "sizes": "192x192", "type": "image/png", "purpose": "any"},
                {"src": "/static/icons/icon-512.png?v=4", "sizes": "512x512", "type": "image/png", "purpose": "any"},
                {"src": "/static/icons/icon-maskable-192.png?v=4", "sizes": "192x192", "type": "image/png", "purpose": "maskable"},
                {"src": "/static/icons/icon-maskable-512.png?v=4", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
            ],
            "shortcuts": [
                {"name": "Painel do Dia", "url": "/time", "icons": [{"src": "/static/icons/icon-192.png?v=4", "sizes": "192x192"}]},
                {"name": "Minhas Notas", "url": "/notas", "icons": [{"src": "/static/icons/icon-192.png?v=4", "sizes": "192x192"}]},
                {"name": "Minhas Tarefas", "url": "/tarefas", "icons": [{"src": "/static/icons/icon-192.png?v=4", "sizes": "192x192"}]},
            ],
        }
        resp = jsonify(dados)
        resp.mimetype = "application/manifest+json"
        return resp

    # ---------------- Notificacoes push ----------------
    @app.route("/push/chave")
    @login_required
    def push_chave():
        try:
            from team import push
            return jsonify(publicKey=push.chave_publica_b64())
        except Exception as e:                 # ex.: biblioteca de criptografia ausente
            app.logger.error("Push indisponivel: %s", e)
            return jsonify(erro="As notificações estão indisponíveis no servidor no momento."), 503

    @app.route("/push/assinar", methods=["POST"])
    @login_required
    def push_assinar():
        """Registra (ou atualiza) este aparelho para receber push."""
        from team.models_workflow import PushSubscription
        d = request.get_json(silent=True) or {}
        endpoint = str(d.get("endpoint") or "")
        chaves = d.get("keys") or {}
        p256dh, auth = str(chaves.get("p256dh") or ""), str(chaves.get("auth") or "")
        if (not endpoint.startswith("https://") or len(endpoint) > 600
                or not (60 <= len(p256dh) <= 200) or not (10 <= len(auth) <= 60)):
            return jsonify(ok=False, erro="assinatura inválida"), 400
        s = PushSubscription.query.filter_by(endpoint=endpoint).first()
        if not s:
            s = PushSubscription(endpoint=endpoint)
            db.session.add(s)
        s.user_id, s.p256dh, s.auth = current_user.id, p256dh, auth   # aparelho pode trocar de login
        s.aparelho = (request.headers.get("User-Agent") or "")[:160]
        s.falhas = 0
        db.session.commit()
        return jsonify(ok=True)

    @app.route("/push/cancelar", methods=["POST"])
    @login_required
    def push_cancelar():
        from team.models_workflow import PushSubscription
        endpoint = str((request.get_json(silent=True) or {}).get("endpoint") or "")
        PushSubscription.query.filter_by(endpoint=endpoint, user_id=current_user.id).delete()
        db.session.commit()
        return jsonify(ok=True)

    @app.route("/push/teste", methods=["POST"])
    @login_required
    def push_teste():
        from team import push
        ok, falhas = push.envia_para_usuario(
            current_user.id, "Teste — Controladoria J&F",
            "As notificações deste aparelho estão funcionando.", url="/alertas", tag="teste")
        if request.is_json or request.form.get("ajax"):
            return jsonify(ok=True, enviados=ok, falhas=falhas)
        if ok:
            flash(f"Notificação de teste enviada para {ok} aparelho(s).", "success")
        elif falhas:
            flash("Não foi possível entregar a notificação. Desative e ative de novo neste aparelho.",
                  "danger")
        else:
            flash("Nenhum aparelho com notificações ativadas. Clique em “Ativar notificações”.",
                  "warning")
        return redirect(request.referrer or url_for("index"))

    @app.route("/sw.js")
    def service_worker():
        """Service worker minimo: so a tela de 'sem conexao'.

        Nao guarda paginas nem dados (o conteudo e autenticado e tem de estar
        sempre atualizado) — so habilita a instalacao como aplicativo."""
        js = r"""
const OFFLINE = '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
  + '<title>Sem conexão</title><body style="margin:0;min-height:100vh;display:grid;place-items:center;'
  + 'font-family:system-ui,sans-serif;background:#16324f;color:#fff;text-align:center;padding:1.5rem">'
  + '<div><img src="/static/icons/icon-192.png?v=4" width="88" height="88" alt="" style="border-radius:20px">'
  + '<h1 style="font-size:1.2rem;margin:1rem 0 .4rem">Sem conexão com a internet</h1>'
  + '<p style="opacity:.8;font-size:.9rem">O portal da Controladoria precisa de conexão.<br>Assim que voltar, recarregue.</p>'
  + '<button onclick="location.reload()" style="margin-top:1rem;padding:.6rem 1.2rem;border:0;border-radius:8px;'
  + 'background:#c9962e;color:#fff;font-weight:600;font-size:.95rem">Tentar de novo</button></div></body>';
self.addEventListener('install', e => { self.skipWaiting(); });
self.addEventListener('activate', e => { e.waitUntil(self.clients.claim()); });
self.addEventListener('fetch', e => {
  if (e.request.mode !== 'navigate') return;          // CSS/JS/imagens: navegador normal
  e.respondWith(fetch(e.request).catch(() =>
    new Response(OFFLINE, {headers: {'Content-Type': 'text/html; charset=utf-8'}})));
});
// ---- notificacoes push ----
self.addEventListener('push', e => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch (_) { d = {b: e.data ? e.data.text() : ''}; }
  const tarefas = [self.registration.showNotification(d.t || 'Controladoria J&F', {
    body: d.b || '', icon: '/static/icons/icon-192.png', badge: '/static/icons/badge-96.png',
    data: {url: d.u || '/', t: d.t || '', b: d.b || '', i: d.i || null},
    tag: d.tag || undefined, renotify: !!d.tag, lang: 'pt-BR'})];
  // numero de pendencias no icone do app (Windows, Mac, iPhone/iPad instalado)
  if (typeof d.n === 'number' && self.navigator && self.navigator.setAppBadge)
    tarefas.push(d.n > 0 ? self.navigator.setAppBadge(d.n) : self.navigator.clearAppBadge());
  e.waitUntil(Promise.all(tarefas).catch(() => {}));
});
self.addEventListener('notificationclick', e => {
  e.notification.close();
  const dd = e.notification.data || {};
  const u = new URL(dd.url || '/', self.location.origin);
  u.searchParams.set('aviso', '1');            // a tela aberta mostra o conteudo do aviso
  const alvo = u.href;
  // guarda o aviso tocado para a pagina ler (Cache API: SW e pagina enxergam)
  const guarda = caches.open('avisos-push').then(c => c.put('/__aviso-push',
    new Response(JSON.stringify({t: dd.t || e.notification.title, b: dd.b || e.notification.body,
                                 i: dd.i || null, em: Date.now()}),
                 {headers: {'Content-Type': 'application/json'}}))).catch(() => {});
  e.waitUntil(guarda.then(() => clients.matchAll({type: 'window', includeUncontrolled: true})).then(janelas => {
    for (const w of janelas) {
      if (w.url.startsWith(self.location.origin) && 'focus' in w) {
        return w.focus().then(f => (f && 'navigate' in f) ? f.navigate(alvo) : f);
      }
    }
    return clients.openWindow(alvo);
  }));
});
"""
        resp = app.response_class(js, mimetype="application/javascript")
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    @app.route("/onde-fica")
    @login_required
    def onde_fica_tela():
        """Guia 'onde fica cada coisa': o que a pessoa quer fazer -> a tela."""
        if not current_user.is_team:
            abort(403)
        from team import onde_fica
        return render_template("onde_fica.html", grupos=onde_fica.por_grupo())

    # ---------------- Busca global ----------------
    @app.route("/buscar")
    @login_required
    def buscar():
        q = (request.args.get("q") or "").strip()
        grupos = []
        if len(q) >= 2 and current_user.is_team:
            from team import onde_fica
            grupos.append(("Onde fica", onde_fica.busca(q)))
        if len(q) >= 2 and current_user.is_controladoria:
            like = f"%{q}%"
            from team.models import Activity, Project, Indicator, TeamMember
            comps = (Company.query
                     .filter(db.or_(Company.name.ilike(like),
                                    Company.code.ilike(like)))
                     .order_by(Company.name).limit(20).all())
            grupos.append(("Empresas", [
                {"titulo": c.name, "sub": c.code + ("" if c.active else " · inativa"),
                 "url": url_for("admin", tab="org")} for c in comps]))

            acts = (Activity.query.filter(Activity.title.ilike(like))
                    .order_by(Activity.due_date).limit(25).all())
            grupos.append(("Atividades", [
                {"titulo": a.title,
                 "sub": ((a.member.name + " · ") if a.member else "")
                        + (a.due_date.strftime("%d/%m/%Y") if a.due_date else "sem prazo"),
                 "url": url_for("team_atividade", aid=a.id)} for a in acts]))

            projs = (Project.query.filter(Project.name.ilike(like))
                     .order_by(Project.name).limit(15).all())
            grupos.append(("Projetos", [
                {"titulo": p.name, "sub": p.status,
                 "url": url_for("team_projeto", pid=p.id)} for p in projs]))

            inds = (Indicator.query.filter(Indicator.title.ilike(like))
                    .limit(15).all())
            grupos.append(("Indicadores", [
                {"titulo": i.title, "sub": i.member.name if i.member else "",
                 "url": url_for("team_indicador", iid=i.id)} for i in inds]))

            from team.models_workflow import Definition
            defs = (Definition.query.filter(Definition.text.ilike(like))
                    .order_by(Definition.list_id, Definition.sort_order).limit(15).all())
            grupos.append(("Definições gerais", [
                {"titulo": (d.text[:90] + ("…" if len(d.text) > 90 else "")),
                 "sub": d.lista.name if d.lista else "",
                 "url": url_for("definicoes", q=q) + f"#def-{d.id}"} for d in defs]))

            pess = (TeamMember.query.filter(TeamMember.name.ilike(like))
                    .limit(10).all())
            grupos.append(("Pessoas", [
                {"titulo": m.name, "sub": "",
                 "url": url_for("team_atividades", member_id=m.id)} for m in pess]))

        grupos = [(nome, itens) for nome, itens in grupos if itens]
        total = sum(len(itens) for _n, itens in grupos)
        return render_template("busca.html", q=q, grupos=grupos, total=total)

    # ---------------- API (notificacoes) ----------------
    @app.route("/api/notifications")
    @login_required
    def api_notifications():
        limit = int(request.args.get("limit", 20))
        ns = (Notification.query.filter_by(user_id=current_user.id)
              .order_by(Notification.created_at.desc()).limit(limit).all())
        return jsonify(notifications=[{
            "id": n.id, "title": n.title, "message": n.message, "type": n.kind,
            "url": n.url, "is_read": n.is_read,
            "created_at": n.created_at.isoformat()} for n in ns])

    @app.route("/api/notifications/<int:nid>/read", methods=["POST"])
    @login_required
    def api_notif_read(nid):
        n = db.session.get(Notification, nid)
        if n and n.user_id == current_user.id:
            n.is_read = True
            db.session.commit()
        return jsonify(ok=True)

    @app.route("/api/notifications/read-all", methods=["POST"])
    @login_required
    def api_notif_read_all():
        Notification.query.filter_by(user_id=current_user.id, is_read=False).update(
            {"is_read": True})
        db.session.commit()
        return jsonify(ok=True)

    @app.errorhandler(403)
    def forbidden(e):
        return render_template("error.html", code=403,
                               msg="Voce nao tem permissao para acessar esta pagina."), 403

    @app.errorhandler(404)
    def notfound(e):
        return render_template("error.html", code=404,
                               msg="Pagina nao encontrada."), 404

    # helper usado pelas rotas do time/workflow
    def _current_competency():
        return current_competency()

    app._current_competency = _current_competency


app = create_app()

if __name__ == "__main__":
    app.run(debug=True, port=5001)
