# -*- coding: utf-8 -*-
"""Motor de atividades: prazos em dia util, geracao mensal e farol do fechamento."""
import fuso
from datetime import date, timedelta, datetime
from functools import lru_cache

from models import db, Company, Competency, Submission
from engine.calendar_br import _br_holidays, business_days  # reutiliza feriados BR
from team.models import (Activity, ClosingTemplateItem, TeamMember)


# --------------------------------------------------------------------------
# Aritmetica de dias uteis (feriados nacionais BR) — feriados memoizados por ano
# --------------------------------------------------------------------------
@lru_cache(maxsize=256)
def _year_holidays(year):
    """Feriados nacionais do ano (memoizado — evita recomputo em loop/lote)."""
    return frozenset(_br_holidays(year))


def is_business_day(d, hol=None):
    """True se d e dia util (seg-sex, exceto feriado nacional)."""
    return d.weekday() < 5 and d not in _year_holidays(d.year)


def add_business_days(start, n):
    """Soma (ou subtrai, se n<0) n dias uteis a partir de `start`.

    n=0 retorna o proprio start se for dia util, senao o proximo dia util.
    """
    if start is None:
        return None
    d = start
    if n == 0:
        while not is_business_day(d):
            d += timedelta(days=1)
        return d
    step = 1 if n > 0 else -1
    remaining = abs(n)
    while remaining > 0:
        d += timedelta(days=step)
        if is_business_day(d):
            remaining -= 1
    return d


def business_days_between(a, b):
    """Numero de dias uteis de a (exclusive) ate b (inclusive). Sinalizado."""
    if a is None or b is None:
        return None
    if a == b:
        return 0
    step = 1 if b > a else -1
    d, count = a, 0
    while d != b:
        d += timedelta(days=step)
        if is_business_day(d):
            count += step
    return count


# --------------------------------------------------------------------------
# Insumo: quando as empresas-ancora "chegaram" (dispara o D+2)
# --------------------------------------------------------------------------
def insumo_ready_date(competency, codes):
    """Data em que a ultima das empresas `codes` teve submissao aceita na competencia.

    Retorna (date|None, recebidas, total). None enquanto faltar alguma.
    """
    if not competency or not codes:
        return None, 0, len(codes or [])
    codes = list(codes)
    total = len(codes)
    companies = {c.code: c for c in Company.query.filter(Company.code.in_(codes)).all()}
    last = None
    received = 0
    for code in codes:
        c = companies.get(code)
        if not c:
            return None, received, total   # empresa nao cadastrada => nao pronto
        sub = (Submission.query
               .filter_by(company_id=c.id, competency_id=competency.id, is_current=True)
               .filter(Submission.status.in_(["aprovado", "aprovado_com_excecao"]))
               .order_by(Submission.version.desc()).first())
        if not sub:
            return None, received, total
        received += 1
        when = (sub.submitted_at.date() if sub.submitted_at else fuso.hoje())
        if last is None or when > last:
            last = when
    return last, received, total


# --------------------------------------------------------------------------
# Calculo de prazo de uma atividade a partir da sua regra
# --------------------------------------------------------------------------
def compute_due(rule, competency):
    """Retorna (due_date|None, provisional_bool) para uma regra de prazo.

    rule = {"base": "deadline"|"insumo"|"fixed_bd", "offset": int, "codes": [...]}
    """
    base = (rule or {}).get("base", "deadline")
    offset = int((rule or {}).get("offset", 0) or 0)

    if base == "deadline":
        if not competency or not competency.deadline:
            return None, True
        return add_business_days(competency.deadline, offset), False

    if base == "insumo":
        ready, _rec, _tot = insumo_ready_date(competency, (rule or {}).get("codes", []))
        if ready is None:
            # ainda nao chegou: prazo provisorio ancorado no 5o DU (proxy de planejamento)
            if competency and competency.deadline:
                return add_business_days(competency.deadline, offset), True
            return None, True
        return add_business_days(ready, offset), False

    if base == "fixed_bd":
        # offset = n-esimo dia util do mes seguinte a competencia
        if not competency:
            return None, True
        y, mo = (competency.year + 1, 1) if competency.month == 12 else \
                (competency.year, competency.month + 1)
        days = business_days(y, mo)
        if not days:
            return None, True
        idx = min(max(offset, 1), len(days)) - 1
        return days[idx], False

    return None, True


# --------------------------------------------------------------------------
# Geracao mensal a partir do template de fechamento
# --------------------------------------------------------------------------
def generate_closing_activities(competency, created_by=None):
    """SINCRONIZA as Activity da competência com o cronograma (template).

    Regenerar reconcilia (não só adiciona):
      - cria as que faltam;
      - ATUALIZA as que ainda existem (responsável, prazo, prioridade, título);
      - REMOVE as em aberto que saíram do cronograma (item inativado/removido ou
        empresa fora do escopo);
      - PRESERVA as concluídas/canceladas (são histórico — nunca mexe nelas).
    Retorna (criadas, atualizadas, removidas, preservadas).
    """
    from team.models import CompanyAssignment
    items = (ClosingTemplateItem.query.filter_by(active=True)
             .order_by(ClosingTemplateItem.sort_order, ClosingTemplateItem.id).all())
    assigns = (CompanyAssignment.query.join(Company)
               .filter(Company.active.is_(True)).all())
    by_company = {a.company_id: a for a in assigns}
    from team.models_workflow import Segment
    prazo_seg = {s.name: (s.prazo_du or 5) for s in Segment.query.all()}

    # 1) conjunto DESEJADO: chave (template_id, company_id) -> dados
    desejado = {}
    for it in items:
        rule = {"base": it.due_base, "offset": it.due_offset,
                "codes": it.insumo_codes}
        due, provisional = compute_due(rule, competency)
        if it.macro:                             # macro: entidades com o selo marcado
            alvos = [(a.company_id, a.member_id) for a in assigns
                     if it.macro in a.deliverables]
        elif it.per_company:                     # todas as empresas da carteira
            alvos = [(a.company_id, a.member_id or it.member_id) for a in assigns]
        elif it.company_ids:                     # uma ou várias empresas específicas
            alvos = []
            for cid in it.company_ids:
                a = by_company.get(cid)
                alvos.append((cid, (a.member_id if a else None) or it.member_id))
        else:                                    # atividade geral do time
            alvos = [(None, it.member_id)]
        for cid, mid in alvos:
            d_due, d_prov, d_rule = due, provisional, rule
            if it.macro:                         # macro: prazo do segmento da entidade
                a = by_company.get(cid)
                du = prazo_seg.get(a.segment if a else None, 5)
                d_rule = {"base": "fixed_bd", "offset": du, "codes": []}
                d_due, d_prov = compute_due(d_rule, competency)
            desejado[(it.id, cid)] = {"it": it, "member_id": mid, "due": d_due,
                                      "prov": d_prov, "rule": d_rule}

    # 1b) coberturas combinadas para ausências aprovadas (substituto escolhido antes de gerar)
    from team.models_workflow import AbsenceCover, Absence
    for cv in (AbsenceCover.query.join(Absence, Absence.id == AbsenceCover.absence_id)
               .filter(Absence.status == "aprovada").all()):
        d = desejado.get((cv.template_id, cv.company_id))
        if d and d["due"] == cv.due_date:
            d["member_id"] = cv.member_id

    # 2) reconcilia com o que já existe (só atividades geradas por template)
    existentes = Activity.query.filter_by(
        competency_id=competency.id, origin="template").all()
    criadas = atualizadas = removidas = preservadas = 0
    vistos = set()
    for act in existentes:
        chave = (act.template_id, act.company_id)
        if act.status in ("concluida", "cancelada"):
            preservadas += 1
            vistos.add(chave)                    # não recria por cima do concluído
            continue
        d = desejado.get(chave)
        if d:                                    # ainda no cronograma -> ATUALIZA
            it = d["it"]
            act.title = it.title
            act.kind = it.kind
            act.priority = it.priority
            act.member_id = d["member_id"]
            act.due_date = d["due"]
            act.due_provisional = d["prov"]
            act.auto_metric = it.auto_metric
            act.sort_order = it.sort_order
            act.due_rule = d["rule"]
            atualizadas += 1
            vistos.add(chave)
        else:                                    # saiu do cronograma -> REMOVE
            db.session.delete(act)
            removidas += 1

    # 3) cria as que faltam
    for chave, d in desejado.items():
        if chave in vistos:
            continue
        it = d["it"]
        act = Activity(
            title=it.title, kind=it.kind, origin="template",
            member_id=d["member_id"], company_id=chave[1],
            competency_id=competency.id, template_id=it.id,
            status="pendente", priority=it.priority,
            due_date=d["due"], due_provisional=d["prov"],
            auto_metric=it.auto_metric, created_by=created_by,
            sort_order=it.sort_order)
        act.due_rule = d["rule"]
        db.session.add(act)
        criadas += 1
    db.session.commit()
    return criadas, atualizadas, removidas, preservadas


def plano_do_mes(competency):
    """O que o cronograma ATUAL geraria para a competência, sem gravar nada.

    Espelha a parte "conjunto desejado" de generate_closing_activities (há teste de paridade).
    Retorna lista de dicts: it (item do cronograma), company_id, member_id, due, provisional."""
    from team.models import CompanyAssignment
    from team.models_workflow import Segment
    items = (ClosingTemplateItem.query.filter_by(active=True)
             .order_by(ClosingTemplateItem.sort_order, ClosingTemplateItem.id).all())
    assigns = (CompanyAssignment.query.join(Company)
               .filter(Company.active.is_(True)).all())
    by_company = {a.company_id: a for a in assigns}
    prazo_seg = {sg.name: (sg.prazo_du or 5) for sg in Segment.query.all()}
    out = []
    for it in items:
        rule = {"base": it.due_base, "offset": it.due_offset, "codes": it.insumo_codes}
        due, provisional = compute_due(rule, competency)
        if it.macro:
            alvos = [(a.company_id, a.member_id) for a in assigns if it.macro in a.deliverables]
        elif it.per_company:
            alvos = [(a.company_id, a.member_id or it.member_id) for a in assigns]
        elif it.company_ids:
            alvos = []
            for cid in it.company_ids:
                a = by_company.get(cid)
                alvos.append((cid, (a.member_id if a else None) or it.member_id))
        else:
            alvos = [(None, it.member_id)]
        for cid, mid in alvos:
            d_due, d_prov = due, provisional
            if it.macro:
                a = by_company.get(cid)
                du = prazo_seg.get(a.segment if a else None, 5)
                d_due, d_prov = compute_due({"base": "fixed_bd", "offset": du, "codes": []}, competency)
            out.append({"it": it, "company_id": cid, "member_id": mid, "due": d_due, "provisional": d_prov})
    return out


def ensure_competency(year, month, nth=5, nth_cons=8):
    """Garante a Competency de (year, month) — cria 'planejada' se faltar.

    Dois prazos: as EMPRESAS mandam o fechamento no 5º dia útil e o
    CONSOLIDADO do grupo sai no 8º (padrão, configurável).
    """
    from engine.calendar_br import deadline_for_competency
    comp = Competency.query.filter_by(year=year, month=month).first()
    if comp:
        return comp
    try:
        dl = deadline_for_competency(year, month, nth=nth)
    except Exception:
        dl = None
    try:
        dl_cons = deadline_for_competency(year, month, nth=nth_cons)
    except Exception:
        dl_cons = None
    comp = Competency(year=year, month=month, deadline=dl,
                      deadline_consolidado=dl_cons, status="planejada")
    db.session.add(comp)
    db.session.commit()
    return comp


def generate_for_range(pairs, created_by=None, nth=5):
    """Sincroniza o cronograma para uma lista de (year, month). Cria as
    competências que faltarem. Retorna
    (criadas, atualizadas, removidas, preservadas, n_competencias)."""
    tot_c = tot_a = tot_r = tot_p = 0
    comps = [ensure_competency(y, m, nth=nth) for (y, m) in pairs]
    for comp in comps:
        c, a, r, p = generate_closing_activities(comp, created_by=created_by)
        tot_c += c
        tot_a += a
        tot_r += r
        tot_p += p
    return tot_c, tot_a, tot_r, tot_p, len(comps)


def refresh_provisional_due_dates(competency):
    """Recalcula prazos de atividades cujo prazo dependia de insumo ainda nao chegado.

    Chamar quando uma submissao das ancoras e aceita. Retorna nº atualizadas.
    """
    acts = (Activity.query.filter_by(competency_id=competency.id, origin="template")
            .filter(Activity.status.in_(["pendente", "em_andamento", "bloqueada"])).all())
    n = 0
    for a in acts:
        rule = a.due_rule
        if not rule:
            continue
        due, provisional = compute_due(rule, competency)
        if due != a.due_date or provisional != a.due_provisional:
            a.due_date = due
            a.due_provisional = provisional
            n += 1
    if n:
        db.session.commit()
    return n


# --------------------------------------------------------------------------
# Auto-metrica: conclui atividades com prova no proprio motor de fechamento
# --------------------------------------------------------------------------
def resolve_auto_metrics(competency):
    """Atividades auto_metric ligadas a uma empresa concluem quando a submissao
    daquela empresa/competencia e aceita (a submissao e a evidencia).
    Retorna nº concluidas nesta passada."""
    acts = (Activity.query.filter_by(competency_id=competency.id, auto_metric=True)
            .filter(Activity.status.in_(["pendente", "em_andamento"]))
            .filter(Activity.company_id.isnot(None)).all())
    n = 0
    for a in acts:
        sub = (Submission.query
               .filter_by(company_id=a.company_id, competency_id=competency.id,
                          is_current=True)
               .filter(Submission.status.in_(["aprovado", "aprovado_com_excecao"]))
               .order_by(Submission.version.desc()).first())
        if sub:
            a.status = "concluida"
            a.done_at = sub.submitted_at or datetime.utcnow()
            n += 1
    if n:
        db.session.commit()
    return n


# --------------------------------------------------------------------------
# Farol do fechamento
# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# Régua do fechamento: os dias úteis do mês seguinte à competência
# --------------------------------------------------------------------------
_DSEM = ["seg", "ter", "qua", "qui", "sex", "sáb", "dom"]


def _mes_seguinte(comp):
    return (comp.year + 1, 1) if comp.month == 12 else (comp.year, comp.month + 1)


def posicao_fechamento(comp, ref=None):
    """(dia útil de hoje, dia útil do prazo) no mês de fechamento — D+n.

    dia útil de hoje = None antes do 1º dia útil (ainda no mês da competência)
    ou fora do mês de fechamento."""
    if not comp:
        return None, None
    from engine.calendar_br import business_days
    ref = ref or fuso.hoje()
    dias = business_days(*_mes_seguinte(comp))
    du_hoje = None
    if dias and dias[0] <= ref <= dias[-1]:
        du_hoje = sum(1 for d in dias if d <= ref)
        if ref not in dias:                  # fim de semana/feriado: conta o último útil
            du_hoje = du_hoje or None
    du_prazo = (dias.index(comp.deadline) + 1) if comp.deadline in dias else None
    return du_hoje, du_prazo


KINDS_FECHAMENTO = ["fechamento", "recorrente"]
KINDS_PROJETO = ["projeto", "spot", "transversal", "indicador"]


def regua(comp, ref=None, member_id=None, kind_filter=None, n_fixo=None, kinds=None):
    """Estrutura da régua do fechamento para o Painel do Dia.

    Colunas = dias úteis D+1..D+N do mês seguinte (N cobre o prazo, as
    atividades e o dia de hoje; mínimo 5). Feriados em dia de semana no meio
    viram coluna listrada. Cada atividade vira um ponto no dia do vencimento:
    'f' concluída · 'a' atrasada · 'h' vence hoje · '' a fazer.
    """
    if not comp:
        return None
    from engine.calendar_br import business_days
    ref = ref or fuso.hoje()
    dias = business_days(*_mes_seguinte(comp))
    if not dias:
        return None
    kinds = kinds or KINDS_FECHAMENTO
    q = Activity.query.filter(Activity.kind.in_(kinds)).filter(Activity.status != "cancelada")
    if set(kinds) & set(KINDS_FECHAMENTO):        # fechamento: preso à competência
        q = q.filter(Activity.competency_id == comp.id)
    else:                                         # projetos: o que vence no mês da régua
        q = q.filter(Activity.due_date.isnot(None),
                     Activity.due_date >= dias[0], Activity.due_date <= dias[-1])
    if member_id:
        q = q.filter(Activity.member_id == member_id)
    acts = q.all()

    def estado(a):
        if a.status == "concluida":
            return "f"
        if a.due_date and a.due_date < ref:
            return "h" if a.em_tolerancia(ref) else "a"       # em tolerância: âmbar, como "vence hoje"
        if a.due_date == ref:
            return "h"
        return ""

    du_hoje, du_prazo = posicao_fechamento(comp, ref)
    ult_ativ = max((dias.index(a.due_date) + 1 for a in acts if a.due_date in dias), default=0)
    # janela: até o prazo + 3 dias úteis (o que vence depois vai para "Depois");
    # uma atividade solta no fim do mês não pode esticar a régua para 20 colunas
    limite = max(5, (du_prazo or 5) + 3)
    n = max(5, du_prazo or 0, min(ult_ativ, limite))
    if du_hoje and du_hoje <= limite + 2:
        n = max(n, du_hoje)
    if n_fixo:                                # visão por pessoa: todas as réguas
        n = min(n_fixo, len(dias))            # com as mesmas colunas
    n = min(n, len(dias))
    cols_dias = dias[:n]
    por_dia = {d: [] for d in cols_dias}
    antes, depois, sem_prazo = [], [], []
    for a in acts:
        if not a.due_date:
            sem_prazo.append(a)
        elif a.due_date in por_dia:
            por_dia[a.due_date].append(a)
        elif a.due_date < cols_dias[0]:
            antes.append(a)
        else:
            depois.append(a)
    ordem = {"f": 0, "a": 1, "h": 2, "": 3}
    cols = []
    for i, d in enumerate(cols_dias):
        if i:                                 # feriado em dia de semana entre dois úteis
            x = cols_dias[i - 1] + timedelta(days=1)
            while x < d:
                if x.weekday() < 5:
                    cols.append({"tipo": "feriado", "data": x, "dsem": _DSEM[x.weekday()]})
                x += timedelta(days=1)
        pts = sorted((estado(a) for a in por_dia[d]), key=lambda e: ordem[e])
        cols.append({"tipo": "dia", "du": i + 1, "data": d, "dsem": _DSEM[d.weekday()],
                     "pts": pts, "hoje": d == ref, "prazo": d == comp.deadline,
                     "prazo_cons": d == comp.deadline_consolidado,
                     "n": len(pts),
                     "c": {e: pts.count(e) for e in ("f", "a", "h", "")}})
    total = len(acts)
    feitas = sum(1 for a in acts if a.status == "concluida")
    atrasadas = [a for a in acts if estado(a) == "a"]
    return {
        "comp": comp, "total": total, "feitas": feitas,
        "pct": round(feitas / total * 100) if total else 0,
        "cols": cols, "n_dias": n, "du_hoje": du_hoje, "du_prazo": du_prazo,
        "prazo": comp.deadline, "prazo_cons": comp.deadline_consolidado,
        "du_prazo_cons": ((dias.index(comp.deadline_consolidado) + 1)
                          if comp.deadline_consolidado in dias else None),
        "antes": [estado(a) for a in antes], "depois": [estado(a) for a in depois],
        "sem_prazo": len(sem_prazo), "n_atrasadas": len(atrasadas),
        "atraso_desde": (min(a.due_date for a in atrasadas) if atrasadas else None),
        "atraso_du": (dias.index(min(a.due_date for a in atrasadas)) + 1
                      if atrasadas and min(a.due_date for a in atrasadas) in dias else None),
        "pico": max([c["n"] for c in cols if c["tipo"] == "dia"] + [1]),
        "n_cols": n,
    }


def regua_por_pessoa(comp, ref=None, membros=None, kinds=None):
    """Uma régua por pessoa, todas com as mesmas colunas (D+1..D+N do time).

    Responde 'quem está afogado hoje?': a faixa mostra onde estão as atividades
    de cada um e os contadores separam atrasadas, de hoje e a fazer.
    """
    geral = regua(comp, ref, kinds=kinds)
    if not geral:
        return []
    from team.models import TeamMember
    membros = membros or (TeamMember.query.filter_by(active=True)
                          .order_by(db.func.lower(TeamMember.name)).all())
    linhas = []
    for m in membros:
        r = regua(comp, ref, member_id=m.id, n_fixo=geral["n_cols"], kinds=kinds)
        if not r or not r["total"]:
            continue
        dias_ = [c for c in r["cols"] if c["tipo"] == "dia"]
        linhas.append({
            "member": m, "cols": dias_, "total": r["total"], "feitas": r["feitas"],
            "pct": r["pct"],
            "atrasadas": sum(c["c"]["a"] for c in dias_) + r["antes"].count("a"),
            "hoje": sum(c["c"]["h"] for c in dias_),
            "afazer": sum(c["c"][""] for c in dias_) + r["depois"].count(""),
            "pico": max([c["n"] for c in dias_] + [1]),
        })
    linhas.sort(key=lambda x: (-x["atrasadas"], -x["hoje"], x["member"].name.lower()))
    return linhas


def farol(competency, ref=None):
    """Contadores de status das atividades de fechamento da competencia."""
    ref = ref or fuso.hoje()
    counts = {"total": 0, "concluida": 0, "atrasada": 0, "vence_hoje": 0,
              "aguardando": 0, "pendente": 0, "em_andamento": 0,
              "bloqueada": 0, "cancelada": 0}
    acts = (Activity.query.filter_by(competency_id=competency.id)
            .filter(Activity.kind.in_(["fechamento", "recorrente"])).all()) \
        if competency else []
    for a in acts:
        counts["total"] += 1
        st = a.effective_status(ref)
        counts[st] = counts.get(st, 0) + 1
    done = counts["concluida"]
    counts["pct"] = round(done / counts["total"] * 100) if counts["total"] else 0
    return counts


def member_farol(competency=None, ref=None):
    """Carga EM ABERTO por membro — espelha a Fila do Dia.

    Conta as atividades em aberto de qualquer competência (antes ficava preso à
    competência atual, então uma atrasada de outro mês aparecia na Fila mas somava
    0 no cartão da pessoa). Ignora prazos provisórios (aguardando insumo)."""
    ref = ref or fuso.hoje()
    out = {}
    acts = (Activity.query
            .filter(Activity.status.in_(["pendente", "em_andamento", "bloqueada"]))
            .all())
    for a in acts:
        if a.due_provisional:
            continue
        mid = a.member_id or 0
        d = out.setdefault(mid, {"total": 0, "atrasada": 0, "vence_hoje": 0,
                                 "aberta": 0})
        d["total"] += 1
        d["aberta"] += 1
        st = a.effective_status(ref)
        if st == "atrasada":
            d["atrasada"] += 1
        elif st == "vence_hoje":
            d["vence_hoje"] += 1
    return out


# --------------------------------------------------------------------------
# Consultas para o Painel do Dia
# --------------------------------------------------------------------------
def day_panel(ref=None, member_id=None, kind_filter=None):
    """Atividades relevantes para 'hoje': atrasadas, vencendo hoje e em andamento.

    kind_filter: 'projeto' (só projetos) | 'fechamento' (tudo menos projeto) | None.
    Retorna dict com listas ordenadas por prioridade/prazo.
    """
    ref = ref or fuso.hoje()
    q = Activity.query.filter(Activity.status.in_(["pendente", "em_andamento", "bloqueada"]))
    if member_id:
        q = q.filter(Activity.member_id == member_id)
    if kind_filter == "projeto":
        q = q.filter(Activity.kind == "projeto")
    elif kind_filter == "fechamento":
        q = q.filter(Activity.kind != "projeto")
    acts = q.all()
    overdue, today, soon, waiting = [], [], [], []
    for a in acts:
        if a.due_provisional:
            continue
        if a.em_tolerancia(ref):
            waiting.append(a)
        elif a.is_overdue(ref):
            overdue.append(a)
        elif a.is_due_today(ref):
            today.append(a)
        elif a.due_date and 0 < (a.due_date - ref).days <= 3:
            soon.append(a)
    prio = {"critica": 0, "alta": 1, "media": 2, "baixa": 3}
    key = lambda a: (a.due_date or date.max, prio.get(a.priority, 2))
    overdue.sort(key=key)
    today.sort(key=lambda a: prio.get(a.priority, 2))
    soon.sort(key=key)
    waiting.sort(key=key)
    return {"overdue": overdue, "today": today, "soon": soon, "waiting": waiting,
            "n_overdue": len(overdue), "n_today": len(today), "n_soon": len(soon),
            "n_waiting": len(waiting)}


def metas_painel(comp, member_id=None):
    """Metas (indicadores) da competência para o Painel do Dia.

    Uma linha por indicador ativo com dono: escala, resultado da competência (se
    já medido) e peso. A medição é sempre manual, feita pelo líder — aqui é só
    visibilidade, inclusive para a própria pessoa.
    """
    from team.models import Indicator, IndicatorResult, TeamMember
    q = Indicator.query.filter_by(active=True).filter(Indicator.member_id.isnot(None))
    if member_id:
        q = q.filter(Indicator.member_id == member_id)
    inds = q.all()
    if not inds:
        return []
    # mensal: resultado DESTA competência; entrega única: o último de qualquer época
    ids = [i.id for i in inds]
    mensal = {i.id for i in inds
              if i.definition and (i.definition.frequencia or "unica") == "mensal"}
    res = {}
    for r in (IndicatorResult.query
              .filter(IndicatorResult.indicator_id.in_(ids))
              .order_by(IndicatorResult.recorded_at).all()):
        if r.indicator_id in mensal:
            if comp and r.competency_id == comp.id:
                res[r.indicator_id] = r
        else:
            res[r.indicator_id] = r
    membros = {m.id: m for m in TeamMember.query.all()}
    por_membro = {}
    for i in inds:
        m = membros.get(i.member_id)
        if not m or not m.active:
            continue
        linha = por_membro.setdefault(i.member_id, {"member": m, "itens": [],
                                                    "medidos": 0, "atingidos": 0})
        r = res.get(i.id)
        linha["itens"].append({"ind": i, "res": r,
                               "outcome": (r.outcome if r else "sem"),
                               "valor": (r.value_label if r else None),
                               "mensal": i.id in mensal})
        if r and r.outcome != "na":
            linha["medidos"] += 1
            if r.outcome in ("atingido", "superado"):
                linha["atingidos"] += 1
    linhas = list(por_membro.values())
    for l in linhas:
        l["itens"].sort(key=lambda x: (not x["mensal"], x["ind"].sort_order or 100,
                                       x["ind"].title))
        l["total"] = len(l["itens"])
        l["entregas_pend"] = sum(1 for x in l["itens"]
                                 if not x["mensal"] and x["outcome"] == "sem")
        l["peso_medido"] = round(sum((x["ind"].weight or 0) for x in l["itens"]
                                     if x["outcome"] not in ("sem", "na")), 1)
        l["peso"] = round(sum(x["ind"].weight or 0 for x in l["itens"]), 1)
    linhas.sort(key=lambda l: l["member"].name.lower())
    return linhas


def vira_competencia(ref=None, gerar=True):
    """No ÚLTIMO dia útil do mês: abre a competência do mês que termina, passa a
    considerá-la a atual e já gera as atividades (que vencem no mês seguinte).

    Sem isso, alguém tinha de trocar a competência na mão todo mês — e o aviso
    às empresas saía com o mês errado. Idempotente: roda uma vez por mês.
    """
    from engine.calendar_br import business_days
    from models import get_setting, set_setting
    ref = ref or fuso.hoje()
    dias = business_days(ref.year, ref.month)
    if not dias or ref != dias[-1]:
        return {"virou": False, "motivo": "não é o último dia útil do mês"}
    marca = f"{ref.year:04d}-{ref.month:02d}"
    if get_setting("virada_competencia") == marca:
        return {"virou": False, "motivo": "já virou neste mês"}
    comp = ensure_competency(ref.year, ref.month)
    if comp.status == "planejada":
        comp.status = "aberta"
    anterior = (Competency.query
                .filter(Competency.status == "aberta", Competency.id != comp.id)
                .order_by(Competency.year.desc(), Competency.month.desc()).first())
    set_setting("competencia_atual_id", str(comp.id))
    db.session.commit()
    criadas = atualizadas = 0
    if gerar:
        criadas, atualizadas, _rm, _pres = generate_closing_activities(comp)
    set_setting("virada_competencia", marca)
    db.session.commit()
    return {"virou": True, "competencia": comp.label, "criadas": criadas,
            "atualizadas": atualizadas,
            "anterior": (anterior.label if anterior else None)}
