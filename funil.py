# -*- coding: utf-8 -*-
"""Funil de assinaturas: visitante qualificado → cadastro (teste) → ativado
→ pagante, por canal e janela, com intervalo de Wilson, classificação do
gargalo, conta da meta e as regras de escalar ou parar.

Honestidade estatística: com menos de 100 observações numa etapa a taxa é
ruído; vai marcada como "amostra insuficiente" e nenhuma regra de escalar ou
parar usa essa taxa.
"""
import datetime as _dt
import json
import math
import os
import re

import crescimento as cfg

AMOSTRA_MIN = 100

# Referências de mercado (ponto de partida, não garantia; recalibrar com o
# dado do próprio app quando cada etapa tiver 100+ observações)
REFERENCIAS = {
    'cadastro': (0.02, 0.05),            # visitante qualificado → cadastro/teste
    'pago_sem_cartao': (0.15, 0.25),     # teste → pago, teste sem cartão
    'pago_com_cartao': (0.40, 0.60),
    'visitante_pago': (0.003, 0.01),
}
TESTE_PEDE_CARTAO = False                # o teste do TurboVenda não pede cartão

# Visitante qualificado (gravado também no _analytics.html): sessão humana,
# no Brasil (fuso do navegador), engajada (2+ páginas ou 30+ s), numa página
# de intenção ligada ao ICP, fora de robô e de tráfego interno (logado/admin).
# As listas de empresas (/empresas/...) ficam de fora: medimos em 09/11 que
# quase todo clique nelas vem de quem procura fornecedor, não de quem vende.
PAGINAS_ICP = re.compile(r'^/($|precos|cadastro|ferramentas|blog|para/|alternativas|comparar|modelos|setores|'
                         r'glossario|lgpd|dados|sobre|cnae)')
ENGAJAMENTO_SEGUNDOS = 30
ENGAJAMENTO_PAGINAS = 2

# Estágio de intenção por tipo de página (T1 fundo, T2 meio, T3 topo)
ESTAGIO_DO_TIPO = {'comparativo': 'T1', 'setor': 'T1', 'preco': 'T1', 'pilar': 'T2', 'ferramenta': 'T2',
                   'modelo': 'T2', 'norma': 'T2', 'satelite': 'T2', 'programatica': 'T3', 'glossario': 'T3'}
ESTAGIO_DO_CAMINHO = [('T1', r'^/(precos|cadastro|comparar|alternativas|setores|para/)'),
                      ('T2', r'^/(ferramentas|modelos|lgpd|blog|dados)'),
                      ('T3', r'^/(glossario|cnae|empresas)')]

# Evento de ativação. Com menos de 10 pagantes não dá para comparar quem
# pagou com quem não pagou: fica como hipótese, tirada do fluxo do produto.
ATIVACAO = {
    'atual': 'aha: o robô entregou o 1º lead com telefone ou e-mail (users.aha_em)',
    'proposta': 'ativado: aha + pelo menos 1 lead contatado pelo app (e-mail, WhatsApp ou mudança de etapa) '
                'nos primeiros 7 dias (users.contato_em)',
    'status': 'hipótese: menos de 10 pagantes para comparar quem paga com quem não paga',
    'por_que': 'em 90 dias, 69% dos testes recentes tiveram o aha e nenhum pagou; só 6 de 70 contataram algum lead. '
               'O valor que o cliente compra é o contato feito, não o lead listado.',
}

DDL = [
    """CREATE TABLE IF NOT EXISTS funil_diagnostico (
        id BIGSERIAL PRIMARY KEY, data DATE NOT NULL, janela SMALLINT NOT NULL, canal TEXT NOT NULL,
        numeros JSONB NOT NULL, gargalo TEXT, motivo TEXT, insuficiente BOOLEAN,
        criado_em TIMESTAMPTZ DEFAULT now(), UNIQUE (data, janela, canal))""",
    """CREATE TABLE IF NOT EXISTS funil_meta (
        data DATE PRIMARY KEY, meta_mensal INTEGER NOT NULL, taxa_cadastro NUMERIC, taxa_pago NUMERIC,
        necessarios_mes INTEGER, qualificados_mes INTEGER, faltam_mes INTEGER, estimativa BOOLEAN, detalhe JSONB)""",
    """CREATE TABLE IF NOT EXISTS funil_mudancas (
        id BIGSERIAL PRIMARY KEY, em TIMESTAMPTZ DEFAULT now(), area TEXT NOT NULL, mudanca TEXT NOT NULL,
        hipotese TEXT, metrica TEXT, ref TEXT UNIQUE)""",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS contato_em TIMESTAMPTZ",
]


def criar_tabelas(cur):
    for sql in DDL:
        cur.execute(sql)


def wilson(k, n, z=1.96):
    """(taxa, mínimo, máximo) do intervalo de 95% de Wilson."""
    if not n:
        return None, None, None
    p = k / n
    den = 1 + z * z / n
    centro = (p + z * z / (2 * n)) / den
    margem = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return p, max(0.0, centro - margem), min(1.0, centro + margem)


def taxa(k, n):
    p, lo, hi = wilson(k or 0, n or 0)
    return {'k': k or 0, 'n': n or 0, 'p': p, 'min': lo, 'max': hi, 'insuficiente': (n or 0) < AMOSTRA_MIN}


def canal_do_toque(toque):
    """Canal do primeiro toque gravado no cadastro (cookies tv_ft)."""
    toque = toque or {}
    us, um = (toque.get('us') or '').lower(), (toque.get('um') or '').lower()
    if us == 'outbound' or um == 'outbound':
        return 'outbound'
    if toque.get('in'):
        return 'indicacao'
    ref = toque.get('ref') or ''
    return cfg.canal_de(('https://' + ref) if ref and '://' not in ref else ref, us, um)


def estagio_do_caminho(caminho):
    for est, rx in ESTAGIO_DO_CAMINHO:
        if re.search(rx, caminho or ''):
            return est
    return 'T2' if caminho == '/' else 'T3'


def _qualificados(cur, dias):
    """Medidos (evento visitante_qualificado) por canal, e a estimativa de
    antes da instrumentação (entrada humana de busca/IA/referência/social em
    página de intenção do ICP; sem medir engajamento)."""
    medidos, inicio = {}, None
    try:
        cur.execute("""SELECT COALESCE(props->>'canal', 'direto') AS canal, COUNT(*) AS n, MIN(criado_em) AS desde
                       FROM eventos WHERE nome = 'visitante_qualificado' AND criado_em > now() - make_interval(days => %s)
                       GROUP BY 1""", (dias,))
        for r in cur.fetchall():
            medidos[r['canal']] = r['n']
            inicio = min(inicio, r['desde']) if inicio else r['desde']
    except Exception:
        cur.connection.rollback()
    estimados = {}
    try:
        cur.execute(r"""SELECT CASE WHEN referrer ~* '(google|bing|duckduckgo|yahoo|ecosia)\.' THEN 'busca'
                              WHEN referrer ~* 'chatgpt|openai|perplexity|copilot|gemini|claude\.ai' THEN 'ia'
                              WHEN referrer ~* 'linkedin|facebook|instagram|t\.co|youtube|whatsapp' THEN 'social'
                              WHEN referrer <> '' THEN 'referencia' ELSE 'direto' END AS canal, COUNT(*) AS n
                       FROM pageviews WHERE entrada AND NOT is_bot AND COALESCE(robo, '') = ''
                         AND created_at > now() - make_interval(days => %s) AND path ~ %s
                       GROUP BY 1""", (dias, PAGINAS_ICP.pattern))
        estimados = {r['canal']: r['n'] for r in cur.fetchall() if r['canal'] != 'direto'}
    except Exception:
        cur.connection.rollback()
    return medidos, estimados, inicio


def medir(cur, dias, agora=None):
    """Funil da janela (coorte de cadastros da janela), total e por canal."""
    agora = agora or _dt.datetime.now(_dt.timezone.utc)
    medidos, estimados, inicio = _qualificados(cur, dias)
    instrumentado = bool(inicio) and (agora - inicio).days >= min(7, dias)
    qual = medidos if instrumentado else estimados
    cur.execute("""SELECT u.id, u.first_touch, u.utm_source, u.indicado_por, u.aha_em, u.contato_em,
                          EXISTS (SELECT 1 FROM eventos e WHERE e.user_id = u.id AND e.nome = 'payment_succeeded') AS pagou,
                          EXISTS (SELECT 1 FROM eventos e WHERE e.user_id = u.id AND e.nome = 'checkout_started') AS checkout
                   FROM users u WHERE u.criado_em > now() - make_interval(days => %s)
                     AND u.schema_name ~ '^emp_[0-9]+$'""", (dias,))
    por = {}
    for u in cur.fetchall():
        ft = u['first_touch'] if isinstance(u['first_touch'], dict) else (json.loads(u['first_touch']) if u['first_touch'] else {})
        if not ft and u['utm_source']:
            ft = {'us': u['utm_source']}
        if u['indicado_por']:
            ft = dict(ft, **{'in': 1})
        canal = canal_do_toque(ft)
        for chave in ('total', canal):
            x = por.setdefault(chave, {'cadastros': 0, 'aha': 0, 'ativados': 0, 'checkout': 0, 'pagantes': 0})
            x['cadastros'] += 1
            x['aha'] += bool(u['aha_em'])
            x['ativados'] += bool(u['aha_em'] and u['contato_em'])
            x['checkout'] += bool(u['checkout'])
            x['pagantes'] += bool(u['pagou'])
    total_q = sum(qual.values())
    saida = {}
    canais = set(por) | set(qual) | {'total'}
    for canal in canais:
        x = por.get(canal, {'cadastros': 0, 'aha': 0, 'ativados': 0, 'checkout': 0, 'pagantes': 0})
        q = total_q if canal == 'total' else qual.get(canal, 0)
        saida[canal] = dict(x, qualificados=q, qualificados_estimados=not instrumentado,
                            taxa_cadastro=taxa(x['cadastros'], q) if q else taxa(0, 0),
                            taxa_aha=taxa(x['aha'], x['cadastros']),
                            taxa_ativacao=taxa(x['ativados'], x['cadastros']),
                            taxa_pago=taxa(x['pagantes'], x['cadastros']))
    return saida


def gargalo(m):
    """Classifica o gargalo pelo funil total. Com amostra insuficiente, a
    classificação vem marcada (não serve para escalar nem parar nada)."""
    t = m['total']
    tc, tp, tat = t['taxa_cadastro'], t['taxa_pago'], t['taxa_aha']
    ref_pago = REFERENCIAS['pago_com_cartao' if TESTE_PEDE_CARTAO else 'pago_sem_cartao']
    if t['qualificados'] >= AMOSTRA_MIN and tc['p'] is not None and tc['p'] < 0.01:
        return 'landing/público', f"cadastro {tc['p']:.1%} do tráfego qualificado (abaixo de 1%)", tc['insuficiente']
    if t['cadastros'] and tp['max'] is not None and tp['max'] < ref_pago[0]:
        if tat['p'] is not None and tat['p'] < 0.4:
            return ('onboarding/ativação', f"só {tat['p']:.0%} dos testes chegam ao primeiro valor e nenhum/pouco paga",
                    tp['insuficiente'])
        return ('oferta/preço', f"teste → pago {tp['p']:.1%} (máx. {tp['max']:.1%}) abaixo da referência "
                f"{ref_pago[0]:.0%}–{ref_pago[1]:.0%}, com {tat['p']:.0%} chegando ao primeiro valor", tp['insuficiente'])
    if t['pagantes'] == 0 and t['cadastros'] >= 20:
        return ('oferta/preço', f"{t['cadastros']} testes e nenhum pagante (amostra abaixo de {AMOSTRA_MIN})", True)
    return 'distribuição', 'taxas dentro da referência ou sem dado; falta tráfego qualificado para a meta', \
        t['qualificados'] < AMOSTRA_MIN


def meta_do_mes(m30, meta_mensal):
    """Visitantes qualificados necessários por mês = meta ÷ (%cadastro × %pago),
    com as taxas reais se houver amostra; senão o ponto médio da referência."""
    t = m30['total']
    ref_pago = REFERENCIAS['pago_com_cartao' if TESTE_PEDE_CARTAO else 'pago_sem_cartao']
    real_c = t['taxa_cadastro']['p'] if not t['taxa_cadastro']['insuficiente'] else None
    real_p = t['taxa_pago']['p'] if not t['taxa_pago']['insuficiente'] and t['taxa_pago']['p'] else None
    pc = real_c or sum(REFERENCIAS['cadastro']) / 2
    pp = real_p or sum(ref_pago) / 2
    necessarios = math.ceil(meta_mensal / (pc * pp)) if pc and pp else None
    return {'meta_mensal': meta_mensal, 'taxa_cadastro': pc, 'taxa_pago': pp, 'necessarios_mes': necessarios,
            'qualificados_mes': t['qualificados'], 'faltam_mes': max(0, (necessarios or 0) - t['qualificados']),
            'estimativa': real_c is None or real_p is None}


def meta_configurada():
    try:
        return max(1, int(os.environ.get('FUNIL_META_MENSAL', '10')))
    except ValueError:
        return 10


def regras(m90, m30):
    """Regras de escalar ou parar. Só valem com amostra suficiente."""
    t = m90['total']
    acoes = []
    if t['qualificados'] >= 1000 and t['pagantes'] == 0 and not t['qualificados_estimados']:
        acoes.append(('parar_conteudo', 'App com 1.000+ visitantes qualificados e nenhum pagante: produção de conteúdo '
                      'novo parada; o gargalo é oferta, onboarding, preço ou produto.'))
    tp = t['taxa_pago']
    if not tp['insuficiente'] and not t['taxa_cadastro']['insuficiente']:
        ref_c = REFERENCIAS['cadastro']
        ref_p = REFERENCIAS['pago_com_cartao' if TESTE_PEDE_CARTAO else 'pago_sem_cartao']
        if t['taxa_cadastro']['p'] >= ref_c[0] and tp['p'] < ref_p[0]:
            acoes.append(('foco_ativacao', 'Cadastro na referência e teste → pago abaixo: foco total em ativação.'))
        elif t['taxa_cadastro']['p'] >= ref_c[0] and tp['p'] >= ref_p[0]:
            acoes.append(('escalar', 'Taxas dentro da referência: escalar conteúdo T1/T2 e canal direto.'))
    return acoes


def politica_ondas(cur, m90, agora=None):
    """Quais estágios podem ser gerados e publicados (Etapa 8).

    T1 sempre. T2 se (a) o tráfego qualificado das páginas T1 tem 100+
    visitas e cadastro ≥ 1%, ou (b) passaram 45 dias da primeira onda T1 com
    menos de 100 visitas qualificadas nelas (aí em lotes de 50 por semana).
    T3 só se as páginas T2 mostrarem cadastro ≥ 0,5% do tráfego qualificado
    delas e indexação ≥ 50% em 21 dias. A regra de parar vale sobre tudo."""
    agora = agora or _dt.datetime.now(_dt.timezone.utc)
    pol = {'T1': True, 'T2': False, 'T2_limite_semana': None, 'T3': False, 'motivos': []}
    if any(a[0] == 'parar_conteudo' for a in regras(m90, m90)):
        pol.update({'T1': False, 'motivos': ['regra de parar: 1.000+ qualificados e nenhum pagante']})
        return pol

    def por_estagio(est):
        cur.execute("""SELECT COUNT(*) AS q FROM eventos WHERE nome = 'visitante_qualificado'
                       AND props->>'estagio' = %s AND criado_em > now() - interval '90 days'""", (est,))
        q = cur.fetchone()['q']
        cad = 0
        cur.execute("SELECT first_touch->>'lp' AS lp FROM users WHERE criado_em > now() - interval '90 days'")
        for r in cur.fetchall():
            if r['lp'] and estagio_do_caminho(r['lp']) == est:
                cad += 1
        return q, cad
    try:
        q1, c1 = por_estagio('T1')
        cur.execute("""SELECT MIN(publicada_em) AS d FROM conteudo_ondas WHERE tipo IN ('comparativo', 'setor', 'preco')""")
        primeira_t1 = cur.fetchone()['d']
        if q1 >= AMOSTRA_MIN and c1 / q1 >= 0.01:
            pol['T2'] = True
            pol['motivos'].append(f'T2 liberado: páginas T1 com {q1} qualificados e {c1} cadastros ({c1 / q1:.1%})')
        elif primeira_t1 and (agora - primeira_t1).days >= 45 and q1 < AMOSTRA_MIN:
            pol.update({'T2': True, 'T2_limite_semana': 50})
            pol['motivos'].append('T2 em lotes de 50/semana: 45 dias da onda T1 sem 100 qualificados (gerar amostra)')
        else:
            pol['motivos'].append(f'T2 aguardando: páginas T1 com {q1} qualificados e {c1} cadastros '
                                  f'(precisa de 100+ com 1%+, ou 45 dias da onda T1)')
        q2, c2 = por_estagio('T2')
        cur.execute("""SELECT COALESCE(SUM(indexadas), 0) AS i, COALESCE(SUM(inspecionadas), 0) AS n FROM conteudo_ondas
                       WHERE tipo IN ('satelite', 'modelo', 'norma', 'pilar', 'ferramenta') AND medida_em IS NOT NULL""")
        r = cur.fetchone()
        indexacao = (r['i'] / r['n']) if r['n'] else None
        if q2 >= AMOSTRA_MIN and c2 / q2 >= 0.005 and indexacao is not None and indexacao >= 0.5:
            pol['T3'] = True
            pol['motivos'].append(f'T3 liberado: T2 com {c2 / q2:.1%} de cadastro e {indexacao:.0%} indexado')
        else:
            pol['motivos'].append(f'T3 aguardando: T2 com {q2} qualificados, {c2} cadastros, indexação '
                                  f'{"sem medida" if indexacao is None else f"{indexacao:.0%}"} '
                                  '(precisa de 0,5%+ de cadastro e 50%+ indexado)')
    except Exception:
        cur.connection.rollback()
        pol['motivos'].append('sem dado para liberar T2/T3')
    return pol


def estagios_liberados(pol):
    return {e for e in ('T1', 'T2', 'T3') if pol.get(e)}


def tipos_liberados(pol):
    est = estagios_liberados(pol)
    return {t for t, e in ESTAGIO_DO_TIPO.items() if e in est}


def registrar_mudanca(cur, area, mudanca, hipotese, metrica, ref):
    cur.execute("""INSERT INTO funil_mudancas (area, mudanca, hipotese, metrica, ref) VALUES (%s, %s, %s, %s, %s)
                   ON CONFLICT (ref) DO NOTHING""", (area, mudanca, hipotese, metrica, ref))


def gravar(cur, hoje, medicoes, meta):
    """medicoes: {janela: medir(...)}; grava diagnóstico por canal e a meta."""
    for janela, m in medicoes.items():
        g, motivo, insuf = gargalo(m)
        for canal, x in m.items():
            cur.execute("""INSERT INTO funil_diagnostico (data, janela, canal, numeros, gargalo, motivo, insuficiente)
                           VALUES (%s, %s, %s, %s, %s, %s, %s)
                           ON CONFLICT (data, janela, canal) DO UPDATE SET numeros = EXCLUDED.numeros,
                           gargalo = EXCLUDED.gargalo, motivo = EXCLUDED.motivo, insuficiente = EXCLUDED.insuficiente""",
                        (hoje, janela, canal, json.dumps(x, default=str), g if canal == 'total' else None,
                         motivo if canal == 'total' else None, x['taxa_pago']['insuficiente']))
    cur.execute("""INSERT INTO funil_meta (data, meta_mensal, taxa_cadastro, taxa_pago, necessarios_mes, qualificados_mes,
                       faltam_mes, estimativa, detalhe) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (data) DO UPDATE SET meta_mensal = EXCLUDED.meta_mensal, taxa_cadastro = EXCLUDED.taxa_cadastro,
                       taxa_pago = EXCLUDED.taxa_pago, necessarios_mes = EXCLUDED.necessarios_mes,
                       qualificados_mes = EXCLUDED.qualificados_mes, faltam_mes = EXCLUDED.faltam_mes,
                       estimativa = EXCLUDED.estimativa, detalhe = EXCLUDED.detalhe""",
                (hoje, meta['meta_mensal'], meta['taxa_cadastro'], meta['taxa_pago'], meta['necessarios_mes'],
                 meta['qualificados_mes'], meta['faltam_mes'], meta['estimativa'], json.dumps(meta, default=str)))
