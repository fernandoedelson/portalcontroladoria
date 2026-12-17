# -*- coding: utf-8 -*-
"""Onde fica cada coisa: o que a pessoa quer fazer -> a tela certa. Alimenta a busca do topo e a tela /onde-fica."""
import unicodedata

# (grupo, o que quero fazer, onde fica, endereço, palavras extras)
CATALOGO = [
    ("Reuniões", "Ver quem já marcou a reunião do fechamento", "Reuniões › Reuniões de resultados", "/reunioes", "agendadas pendentes tabela empresas"),
    ("Reuniões", "Marcar uma reunião à mão (a empresa ligou)", "Reuniões › Reuniões de resultados", "/reunioes", "marcar manual telefone convite"),
    ("Reuniões", "Remarcar ou cancelar uma reunião", "Reuniões › Reuniões de resultados", "/reunioes", "remarcar mudar data cancelar convite"),
    ("Reuniões", "Liberar o 2º dia para uma empresa", "Reuniões › Reuniões de resultados (coluna 2º dia) ou Links por empresa", "/reunioes", "segundo dia estender abrir agenda dia extra"),
    ("Reuniões", "Reenviar o link ou o convite da reunião", "Reuniões › Reuniões de resultados ou Links por empresa", "/reunioes/links", "reenviar link convite e-mail"),
    ("Reuniões", "Definir os horários de atendimento de cada pessoa", "Reuniões › Agenda e horários", "/agenda-reunioes", "janela horario disponibilidade bloquear ferias feriado"),
    ("Reuniões", "Bloquear um período na agenda", "Reuniões › Agenda e horários", "/agenda-reunioes", "bloqueio ausencia"),
    ("Reuniões", "Dia da reunião de uma empresa (d.u. ou data fixa)", "Reuniões › Links por empresa", "/reunioes/links", "dia util data fixa prazo"),
    ("Reuniões", "Duração da reunião (por empresa ou por segmento)", "Reuniões › Links por empresa", "/reunioes/links", "minutos tempo 90 energia"),
    ("Reuniões", "Link do Teams de cada empresa", "Reuniões › Links por empresa", "/reunioes/links", "teams local sala"),
    ("Reuniões", "Responsáveis da empresa que recebem os convites", "Reuniões › Links por empresa › Detalhes", "/reunioes/links", "contatos e-mails destinatarios incluir remover"),
    ("Reuniões", "Copiar os líderes no convite", "Reuniões › Links por empresa", "/reunioes/links", "lider copia cc"),
    ("Reuniões", "E-mails sempre copiados em todos os convites", "Reuniões › Convites e configuração", "/reunioes/convites", "fixos copia cc organizador"),
    ("Reuniões", "Título, duração padrão e antecedência dos convites", "Reuniões › Convites e configuração", "/reunioes/convites", "configuracao padrao janela"),
    ("Reuniões", "Simular a jornada da empresa / convite de teste", "Reuniões › Convites e configuração", "/reunioes/convites", "simulacao teste"),
    ("Empresas", "Cadastrar ou editar uma empresa (responsável, entregas)", "Empresas › Cadastro (Entidades)", "/admin?tab=carteira", "entidade cadastro cluster segmento carga"),
    ("Empresas", "Ver quem cuida de cada empresa", "Empresas › Carteira do Time", "/carteira", "carteira responsavel quem atende"),
    ("Empresas", "Mudar o texto do aviso de prazo às empresas", "Empresas › Avisos de prazo", "/avisos-empresas", "mensagem texto aviso fechamento"),
    ("Empresas", "Enviar agora o aviso de prazo ou ver o histórico de envios", "Empresas › Avisos de prazo", "/avisos-empresas", "historico enviados lembrete"),
    ("Empresas", "Mandar um arquivo por e-mail a uma empresa", "Empresas › E-mail com anexo", "/empresas/anexo", "anexo arquivo pdf excel enviar copia controladoria"),
    ("Fechamento do mês", "Ver quem já enviou os documentos do fechamento", "Fechamento do mês › Report do Fechamento", "/report-fechamento", "report painel template endividamento entregues atrasados"),
    ("Fechamento do mês", "Enviar o report por e-mail ou ligar o envio automático", "Fechamento do mês › Report do Fechamento", "/report-fechamento", "report envio automatico lista"),
    ("Fechamento do mês", "Cadastrar atividades recorrentes e gerar as do mês", "Fechamento do mês › Cronograma", "/cronograma", "recorrente gerar mes cronograma template"),
    ("Fechamento do mês", "Resumo semanal e envio à liderança", "Fechamento do mês › Resumo semanal", "/resumo", "resumo lideranca semanal"),
    ("Hoje", "O que vence hoje e o que está atrasado", "Hoje › Painel do Dia", "/time", "painel dia fila atrasadas"),
    ("Hoje", "Concluir ou reatribuir atividades", "Hoje › Atividades", "/atividades", "atividade concluir lote reatribuir"),
    ("Hoje", "Minhas pendências pessoais, com aviso de vencimento", "Hoje › Minhas Tarefas", "/tarefas", "tarefa lembrete amanha"),
    ("Hoje", "Anotações à mão ou digitadas", "Hoje › Minhas Notas", "/notas", "nota caneta caderno rascunho"),
    ("Time e planejamento", "Metas e medição dos indicadores", "Time e planejamento › Indicadores & Metas", "/indicadores", "indicador meta medir peso"),
    ("Time e planejamento", "Projetos, marcos e responsáveis", "Time e planejamento › Projetos", "/projetos", "projeto marco"),
    ("Time e planejamento", "Carga de trabalho de cada pessoa", "Time e planejamento › Capacidade", "/capacidade", "capacidade carga horas"),
    ("Time e planejamento", "Pedir ou aprovar férias e ver o que fica descoberto", "Time e planejamento › Férias e Ausências", "/ausencias", "ferias ausencia folga aprovar descoberta cobertura sem responsavel"),
    ("Time e planejamento", "O que ficou definido nas reuniões", "Time e planejamento › Definições Gerais", "/definicoes", "definicoes regras decisoes"),
    ("Time e planejamento", "Atas de reunião", "Time e planejamento › Atas", "/atas", "ata reuniao"),
    ("Configurações", "Listas de e-mail (líderes, protocolo, report)", "Configurações › Comunicação", "/comunicacao#listas", "lista destinatarios lideres protocolo"),
    ("Configurações", "Régua de avisos de cada pessoa e horário dos envios", "Configurações › Comunicação", "/comunicacao", "regua alerta horario"),
    ("Configurações", "Matriz de alertas do time", "Configurações › Comunicação (Matriz de alertas)", "/alertas", "alertas matriz"),
    ("Configurações", "Feriados e prazos", "Configurações › Feriados", "/feriados", "feriado calendario recalcular prazo"),
    ("Configurações", "Criar usuários, mudar perfis e redefinir senhas", "Configurações › Administração › Usuários (só Controladoria)", "/admin?tab=usuarios", "usuario perfil senha acesso login"),
    ("Configurações", "Competência, agendador, time e empresas", "Configurações › Administração", "/admin", "competencia agendador time organizacao"),
    ("Configurações", "Trocar a minha senha", "Menu do seu nome (canto superior direito) › Alterar senha", "/change-password", "senha trocar"),
]


def _norm(t):
    t = unicodedata.normalize("NFKD", t or "").encode("ascii", "ignore").decode().lower()
    return t


def busca(q, limite=8):
    """Itens do catálogo que combinam com todas as palavras digitadas."""
    palavras = [p for p in _norm(q).split() if len(p) >= 2]
    if not palavras:
        return []
    achados = []
    for grupo, quero, onde, url, extra in CATALOGO:
        alvo = _norm(f"{grupo} {quero} {onde} {extra}")
        if all(p in alvo for p in palavras):
            pontos = sum(3 if p in _norm(quero) else 1 for p in palavras)
            achados.append((-pontos, quero, onde, url))
    achados.sort()
    return [{"titulo": q_, "sub": o, "url": u} for _p, q_, o, u in achados[:limite]]


def por_grupo():
    ordem, out = [], {}
    for grupo, quero, onde, url, _x in CATALOGO:
        if grupo not in out:
            out[grupo] = []
            ordem.append(grupo)
        out[grupo].append({"quero": quero, "onde": onde, "url": url})
    return [(g, out[g]) for g in ordem]
