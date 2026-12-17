# -*- coding: utf-8 -*-
"""Cobertura de ausências: o que fica sem dono quando alguém sai.

Une (1) as atividades JÁ geradas, em aberto, do responsável com vencimento no período e
(2) as que o cronograma de hoje vai gerar nos meses que ainda não têm atividades
(projeção: dia útil de cada item ativo + macro-atividades das entidades)."""
from datetime import date, timedelta

from models import db, Competency
from team.models import Activity
from team import engine

ABERTAS = ["pendente", "em_andamento", "bloqueada"]
MAX_DIAS = 400            # teto do período analisado


def _competencia(y, m):
    """Competência do banco ou, se não existir, uma provisória (não gravada) com os prazos padrão."""
    comp = Competency.query.filter_by(year=y, month=m).first()
    if comp:
        return comp
    from engine.calendar_br import deadline_for_competency
    from models import get_setting
    try:
        nth = int(get_setting("closing_nth_bday", "5") or 5)
        nth_cons = int(get_setting("closing_nth_bday_cons", "8") or 8)
    except ValueError:
        nth, nth_cons = 5, 8
    try:
        dl = deadline_for_competency(y, m, nth=nth)
        dlc = deadline_for_competency(y, m, nth=nth_cons)
    except Exception:
        dl = dlc = None
    return Competency(year=y, month=m, deadline=dl, deadline_consolidado=dlc, status="planejada")


def _meses(ini, fim):
    """Competências cujo vencimento pode cair em [ini, fim]: o fechamento vence no mês seguinte."""
    y, m = ini.year, ini.month
    for _ in range(3):                                 # folga para prazos que passam para o outro mês
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    while (y, m) <= (fim.year, fim.month):
        yield y, m
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def descobertas(member_id, ini, fim, absence_id=None):
    """Itens que ficariam sem o responsável entre ini e fim (inclusive), ordenados por vencimento.

    Cada item: titulo, empresa, due, real (True = atividade já existe), id, macro, chave, cobre
    (substituto já combinado, só para previstas, quando absence_id é dado)."""
    if not member_id or not ini or not fim:
        return []
    if fim < ini:
        ini, fim = fim, ini
    fim = min(fim, ini + timedelta(days=MAX_DIAS))
    itens = []
    reais = (Activity.query.filter_by(member_id=member_id).filter(Activity.status.in_(ABERTAS))
             .filter(Activity.due_date.isnot(None), Activity.due_date >= ini, Activity.due_date <= fim)
             .order_by(Activity.due_date).all())
    for a in reais:
        itens.append({"titulo": a.title, "empresa": a.company.name if a.company else "",
                      "due": a.due_date, "real": True, "id": a.id, "macro": None,
                      "chave": f"a{a.id}", "cobre": None})
    from models import Company
    from team.models_workflow import AbsenceCover
    cobre = {}
    if absence_id:
        cobre = {(v.template_id, v.company_id, v.due_date): v.member_id
                 for v in AbsenceCover.query.filter_by(absence_id=absence_id).all()}
    nomes = {}
    for y, m in _meses(ini, fim):
        comp = _competencia(y, m)
        ja = set()
        if comp.id:
            ja = {(x.template_id, x.company_id) for x in
                  Activity.query.filter_by(competency_id=comp.id, origin="template").all()}
        for p in engine.plano_do_mes(comp):
            if p["member_id"] != member_id or not p["due"] or not (ini <= p["due"] <= fim):
                continue
            if (p["it"].id, p["company_id"]) in ja:
                continue                                  # já gerada: entra pelas atividades reais
            cid = p["company_id"]
            if cid and cid not in nomes:
                c = db.session.get(Company, cid)
                nomes[cid] = c.name if c else ""
            itens.append({"titulo": p["it"].title, "empresa": nomes.get(cid, ""), "due": p["due"],
                          "real": False, "id": None, "macro": p["it"].macro,
                          "chave": f"t{p['it'].id}_{cid or 0}_{p['due'].isoformat()}",
                          "cobre": cobre.get((p["it"].id, cid, p["due"]))})
    itens.sort(key=lambda x: (x["due"], x["titulo"], x["empresa"]))
    return itens
