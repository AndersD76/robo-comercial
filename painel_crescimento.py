# -*- coding: utf-8 -*-
"""Painel interno /admin/crescimento: SEO, GEO, conversão, filas e custos.

Cada seção é uma consulta isolada: se uma falhar (tabela ainda vazia, por
exemplo), o painel mostra as outras.
"""
import json

from flask import jsonify, redirect, request

import crescimento as cfg
import conteudo_motor as cm
import iscas

ROBOS_IA = ('GPTBot', 'OAI-SearchBot', 'ChatGPT-User', 'ClaudeBot', 'Claude-SearchBot', 'Claude-User',
            'PerplexityBot', 'Perplexity-User', 'Google-Extended', 'Applebot')
CTR_ESPERADO = {1: .28, 2: .15, 3: .11, 4: .08, 5: .07, 6: .05, 7: .04, 8: .035, 9: .03, 10: .025}
_IA_REF = r"chatgpt|openai|perplexity|copilot|gemini|claude\.ai"
_BUSCA_REF = r"(^|\.)(google|bing|duckduckgo)\."


# Tarefas do dono: no máximo 3, cada uma com menos de 10 minutos e o passo a
# passo de clique. Ficam no topo do painel, que o Prospecta mostra na aba
# Crescimento. Trocar a lista quando forem feitas (01/12/2026).
TAREFAS_DONO = [
    {'titulo': 'Testar a compra de verdade: pagar R$ 48,50 e pedir a devolução',
     'minutos': 7, 'ancora': '',
     'por_que': 'Ninguém nunca pagou no TurboVenda: este teste confere Pix, liberação do plano e devolução '
                'com dinheiro real, que o ambiente de teste do Mercado Pago não cobre.',
     'passos': ['Abra uma janela anônima em turbovenda.com.br/cadastro e crie uma conta com um e-mail que '
                'nunca foi usado no TurboVenda.',
                'No painel, clique em "Assinar: 1º mês pela metade" e depois em "Pagar R$ 48,50 com Pix".',
                'Pague o Pix pelo app do banco. A tela muda sozinha para "Pagamento confirmado".',
                'Volte ao painel: aparece a faixa verde "Garantia de 7 dias". Clique em "Pedir devolução" e confirme.',
                'Confira no app do banco que os R$ 48,50 voltaram (Pix devolvido na hora).']},
    {'titulo': 'Mandar 10 mensagens do canal direto (1 clique cada)',
     'minutos': 8, 'ancora': '#canal',
     'por_que': '500 empresas com mensagem pronta e nenhum envio até hoje. Prospecção para quem nunca se '
                'cadastrou é manual por regra: o app prepara e você envia.',
     'passos': ['Desça até "Canal direto: prospects de hoje".',
                'Na 1ª linha, clique em "WhatsApp" (ou "E-mail"): abre com a mensagem pronta.',
                'Confira, envie e volte. Clique em "Enviei".',
                'Repita até 10 envios.']},
    {'titulo': 'Publicar 3 posts prontos no LinkedIn',
     'minutos': 6, 'ancora': '#distribuicao',
     'por_que': '251 posts prontos, com link rastreado, e nenhum publicado. Cada post leva gente para uma '
                'página do site com o botão de teste grátis.',
     'passos': ['Desça até "Fila de distribuição".',
                'Na 1ª linha com canal "linkedin", clique em "ver" e copie o texto com o link.',
                'No LinkedIn, clique em "Começar publicação", cole e publique.',
                'Volte e mude o status da linha para "publicado". Repita mais 2 vezes.']},
]


def caminho(url):
    return (url or '').replace(cfg.SITE, '').split('?')[0].split('#')[0] or '/'


def cluster_da_url(url, mapa_paginas):
    p = caminho(url)
    if p in mapa_paginas:
        return mapa_paginas[p]
    for prefixo, cl in (('/cnae', 'cnae'), ('/empresas', 'listas'), ('/lgpd', 'lgpd'), ('/alternativas', 'ferramentas'),
                        ('/comparar', 'ferramentas'), ('/glossario', 'gestao'), ('/modelos', 'abordagem'),
                        ('/dados', 'listas'), ('/para/', 'setores'), ('/setores', 'setores')):
        if p.startswith(prefixo):
            return cl
    if p.startswith('/ferramentas/'):
        isca_id = iscas.POR_SLUG.get(p.split('/')[2])
        return iscas.ISCAS[isca_id]['cluster'] if isca_id else 'ferramentas'
    if p.startswith('/blog/'):
        try:
            import links_internos
            slug = p.split('/')[2]
            for k, v in links_internos.CLUSTERS.items():
                if slug == v['pilar'] or slug in v['satelites']:
                    return k
        except Exception:
            pass
        return 'prospeccao'
    return 'marca' if p in ('/', '/precos', '/cadastro') else 'outros'


def dados_painel(c, filtro=None):
    filtro = filtro or {}
    d = {}

    def secao(nome, fn):
        try:
            d[nome] = fn()
        except Exception as e:  # tabela ainda não existe, por exemplo
            c.connection.rollback()
            d[nome] = []
            d.setdefault('_erros', []).append(f'{nome}: {type(e).__name__}')

    def todos(sql, params=()):
        c.execute(sql, params)
        return [dict(r) for r in c.fetchall()]

    onde, params = ['1=1'], []
    if filtro.get('tipo'):
        onde.append('tipo = %s')
        params.append(filtro['tipo'])
    if filtro.get('cluster'):
        onde.append('cluster = %s')
        params.append(filtro['cluster'])
    w = ' AND '.join(onde)

    secao('status', lambda: todos(f'SELECT tipo, status, COUNT(*) AS n FROM conteudo_paginas WHERE {w} '
                                  'GROUP BY 1, 2 ORDER BY 1, 2', params))
    secao('ondas', lambda: todos('SELECT * FROM conteudo_ondas ORDER BY id DESC LIMIT 15'))
    secao('pausas', lambda: todos('SELECT * FROM conteudo_pausas ORDER BY pausado_em DESC'))
    secao('indexacao', lambda: todos("""SELECT sitemap, enviadas, indexadas FROM busca_sitemaps WHERE fonte = 'google'
                                        AND coletado_em = (SELECT MAX(coletado_em) FROM busca_sitemaps WHERE fonte = 'google')
                                        ORDER BY sitemap"""))

    def mapa_paginas():
        c.execute('SELECT url, cluster FROM conteudo_paginas')
        return {r['url']: r['cluster'] for r in c.fetchall()}

    def seo_clusters():
        mp = mapa_paginas()
        c.execute("""SELECT pagina, SUM(cliques) AS cliques, SUM(impressoes) AS impressoes,
                            SUM(posicao * impressoes) / NULLIF(SUM(impressoes), 0) AS pos
                     FROM busca_consultas WHERE fonte = 'google' AND consulta = '*' AND data > current_date - 28
                     GROUP BY pagina""")
        por = {}
        for r in c.fetchall():
            cl = cluster_da_url(r['pagina'], mp)
            x = por.setdefault(cl, {'cluster': cl, 'paginas': 0, 'cliques': 0, 'impressoes': 0, 'pos_peso': 0.0})
            x['paginas'] += 1
            x['cliques'] += r['cliques'] or 0
            x['impressoes'] += r['impressoes'] or 0
            x['pos_peso'] += float(r['pos'] or 0) * (r['impressoes'] or 0)
        for x in por.values():
            x['ctr'] = round(100 * x['cliques'] / x['impressoes'], 2) if x['impressoes'] else 0
            x['posicao'] = round(x['pos_peso'] / x['impressoes'], 1) if x['impressoes'] else None
            x['nome'] = cfg.CLUSTERS.get(x['cluster'], {}).get('nome', x['cluster'])
        lista = sorted(por.values(), key=lambda x: -x['cliques'])
        if filtro.get('cluster'):
            lista = [x for x in lista if x['cluster'] == filtro['cluster']]
        return lista
    secao('seo_clusters', seo_clusters)
    secao('consultas_novas', lambda: todos("""SELECT consulta, SUM(impressoes) AS impressoes, SUM(cliques) AS cliques,
                                                    ROUND(AVG(posicao)::numeric, 1) AS posicao
                                             FROM busca_consultas WHERE fonte = 'google' AND consulta <> '*'
                                             GROUP BY consulta HAVING MIN(data) > current_date - 10
                                             ORDER BY 2 DESC LIMIT 25"""))
    secao('oportunidades', lambda: todos("""SELECT consulta, pagina, SUM(impressoes) AS impressoes, SUM(cliques) AS cliques,
                                                  ROUND((SUM(posicao * impressoes) / NULLIF(SUM(impressoes), 0))::numeric, 1) AS posicao
                                           FROM busca_consultas WHERE fonte = 'google' AND consulta <> '*' AND data > current_date - 28
                                           GROUP BY 1, 2 HAVING SUM(impressoes) >= 30
                                              AND SUM(posicao * impressoes) / NULLIF(SUM(impressoes), 0) BETWEEN 4 AND 15
                                           ORDER BY 3 DESC LIMIT 30"""))

    def ctr_baixo():
        c.execute("""SELECT pagina, SUM(impressoes) AS impressoes, SUM(cliques) AS cliques,
                            SUM(posicao * impressoes) / NULLIF(SUM(impressoes), 0) AS posicao
                     FROM busca_consultas WHERE fonte = 'google' AND consulta = '*' AND data > current_date - 28
                     GROUP BY 1 HAVING SUM(impressoes) >= 200""")
        saida = []
        for r in c.fetchall():
            pos = round(float(r['posicao'] or 99))
            esperado = CTR_ESPERADO.get(pos)
            ctr = (r['cliques'] or 0) / r['impressoes']
            if esperado and ctr < esperado / 2:
                saida.append({'pagina': caminho(r['pagina']), 'impressoes': r['impressoes'], 'ctr': round(ctr * 100, 2),
                              'esperado': round(esperado * 100, 1), 'posicao': pos})
        return sorted(saida, key=lambda x: -x['impressoes'])[:25]
    secao('ctr_baixo', ctr_baixo)
    secao('sem_impressao', lambda: todos(f"""SELECT p.url, p.tipo, p.publicado_em FROM conteudo_paginas p
                                             WHERE p.status = 'publicada' AND p.publicado_em < now() - interval '30 days'
                                               AND {w.replace('tipo', 'p.tipo').replace('cluster', 'p.cluster')}
                                               AND NOT EXISTS (SELECT 1 FROM busca_consultas b WHERE b.fonte = 'google'
                                                   AND b.consulta = '*' AND b.pagina = %s || p.url AND b.impressoes > 0)
                                             ORDER BY p.publicado_em LIMIT 30""", params + [cfg.SITE]))
    secao('geo_robos', lambda: todos("""SELECT path, robo, COUNT(*) AS n, MAX(created_at) AS ultimo FROM pageviews
                                        WHERE robo = ANY(%s) AND created_at > now() - interval '28 days'
                                        GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 40""", (list(ROBOS_IA),)))
    secao('geo_visitas', lambda: todos(f"""SELECT path, COUNT(*) AS n FROM pageviews WHERE entrada AND NOT is_bot
                                          AND created_at > now() - interval '28 days' AND referrer ~* '{_IA_REF}'
                                          GROUP BY 1 ORDER BY 2 DESC LIMIT 25"""))
    secao('geo_sov', lambda: todos("""SELECT rodada, COUNT(*) AS perguntas, SUM(CASE WHEN citou THEN 1 ELSE 0 END) AS citado,
                                             SUM(CASE WHEN nos_resultados THEN 1 ELSE 0 END) AS nos_resultados
                                      FROM share_of_voice GROUP BY 1 ORDER BY 1 DESC LIMIT 6"""))

    def funil_iscas():
        c.execute("""SELECT props->>'isca_id' AS isca, nome, COUNT(*) AS n FROM eventos
                     WHERE criado_em > now() - interval '28 days'
                       AND nome IN ('isca_vista', 'isca_iniciada', 'isca_concluida', 'lead_capturado', 'cta_produto_clicado')
                     GROUP BY 1, 2""")
        por = {}
        for r in c.fetchall():
            if r['isca']:
                por.setdefault(r['isca'], {})[r['nome']] = r['n']
        saida = []
        for k, v in iscas.ISCAS.items():
            if filtro.get('isca') and filtro['isca'] != k:
                continue
            x = por.get(k, {})
            vistas = x.get('isca_vista', 0)
            saida.append({'isca': k, 'nome': v['nome'], 'vistas': vistas, 'iniciadas': x.get('isca_iniciada', 0),
                          'concluidas': x.get('isca_concluida', 0), 'leads': x.get('lead_capturado', 0),
                          'cta': x.get('cta_produto_clicado', 0),
                          'conv': round(100 * x.get('lead_capturado', 0) / vistas, 1) if vistas else None})
        return sorted(saida, key=lambda x: -(x['vistas'] or 0))
    secao('funil_iscas', funil_iscas)
    secao('funil_organico', lambda: todos(f"""
        WITH v AS (SELECT COUNT(*) AS n FROM pageviews WHERE entrada AND NOT is_bot AND created_at > now() - interval '28 days'
                   AND (referrer ~* '{_BUSCA_REF}' OR referrer ~* '{_IA_REF}')),
             e AS (SELECT nome, COUNT(*) AS n FROM eventos WHERE criado_em > now() - interval '28 days' GROUP BY 1),
             u AS (SELECT COUNT(*) AS n FROM users WHERE criado_em > now() - interval '28 days'
                   AND COALESCE(first_touch->>'ref', '') ~* '(google|bing|duckduckgo|chatgpt|perplexity|copilot|gemini|claude)'),
             p AS (SELECT COUNT(DISTINCT e.user_id) AS n FROM eventos e JOIN users us ON us.id = e.user_id
                   WHERE e.nome = 'payment_succeeded' AND e.criado_em > now() - interval '28 days'
                   AND COALESCE(us.first_touch->>'ref', '') ~* '(google|bing|duckduckgo|chatgpt|perplexity|copilot|gemini|claude)')
        SELECT 'Visitas orgânicas (busca + IA)' AS etapa, (SELECT n FROM v) AS n
        UNION ALL SELECT 'Iscas vistas', COALESCE((SELECT n FROM e WHERE nome = 'isca_vista'), 0)
        UNION ALL SELECT 'Iscas concluídas', COALESCE((SELECT n FROM e WHERE nome = 'isca_concluida'), 0)
        UNION ALL SELECT 'Leads', COALESCE((SELECT n FROM e WHERE nome = 'lead_capturado'), 0)
        UNION ALL SELECT 'Cadastros orgânicos', (SELECT n FROM u)
        UNION ALL SELECT 'Pagantes orgânicos', (SELECT n FROM p)"""))
    secao('receita_cluster', lambda: receita_por_cluster(c, mapa_paginas()))
    secao('top_leads', lambda: todos("""SELECT regexp_replace(split_part(pagina, '?', 1), '^https?://[^/]+', '') AS pagina,
                                               COUNT(*) AS leads FROM leads_isca WHERE criado_em > now() - interval '90 days'
                                        GROUP BY 1 ORDER BY 2 DESC LIMIT 20"""))
    secao('top_sem_lead', lambda: todos(f"""SELECT v.path, v.n AS visitas FROM (
                                              SELECT path, COUNT(*) AS n FROM pageviews WHERE entrada AND NOT is_bot
                                              AND created_at > now() - interval '28 days' AND referrer ~* '{_BUSCA_REF}'
                                              GROUP BY 1) v
                                           WHERE NOT EXISTS (SELECT 1 FROM leads_isca l WHERE l.criado_em > now() - interval '28 days'
                                              AND regexp_replace(split_part(l.pagina, '?', 1), '^https?://[^/]+', '') = v.path)
                                           ORDER BY 2 DESC LIMIT 20"""))
    secao('revisao', lambda: todos(f"""SELECT p.url, p.tipo, p.cluster, p.titulo, p.status,
                                              (SELECT motivo FROM conteudo_qualidade q WHERE q.url = p.url
                                               ORDER BY verificado_em DESC LIMIT 1) AS motivo
                                       FROM conteudo_paginas p WHERE p.status IN ('revisao', 'rascunho')
                                         AND {w.replace('tipo', 'p.tipo').replace('cluster', 'p.cluster')}
                                       ORDER BY p.tipo = 'norma' DESC, p.atualizado_em DESC LIMIT 60""", params))
    secao('alvos', lambda: todos("SELECT * FROM alvos_link ORDER BY status = 'novo' DESC, tipo, nome LIMIT 200"))
    secao('pecas', lambda: todos('SELECT id, tipo, titulo, destino, status, LEFT(texto, 400) AS texto FROM pecas_offpage ORDER BY tipo, id'))
    secao('distribuicao', lambda: todos("""SELECT id, url, canal, status, LEFT(texto, 500) AS texto, link_utm
                                           FROM fila_distribuicao ORDER BY status = 'rascunho' DESC, criado_em DESC LIMIT 60"""))
    secao('leads', lambda: todos("""SELECT id, criado_em, email, nome, empresa, isca, cluster, opt_in_marketing, passo_sequencia,
                                           descadastrado_em, resultado->>'resumo' AS resumo,
                                           regexp_replace(split_part(pagina, '?', 1), '^https?://[^/]+', '') AS pagina
                                    FROM leads_isca ORDER BY id DESC LIMIT 50"""))
    secao('anotacoes', lambda: todos('SELECT em, tipo, texto FROM anotacoes ORDER BY em DESC LIMIT 40'))
    secao('linha_base', lambda: todos("""SELECT metrica, MIN(data) AS desde,
                                                (ARRAY_AGG(valor ORDER BY data))[1] AS inicial,
                                                (ARRAY_AGG(valor ORDER BY data DESC))[1] AS atual
                                         FROM linha_base GROUP BY 1 ORDER BY 1"""))
    secao('mapa', lambda: todos("""SELECT cluster, intencao, COUNT(*) AS consultas, COUNT(pagina) AS com_pagina
                                   FROM mapa_buscas GROUP BY 1, 2 ORDER BY 3 DESC"""))
    secao('mapa_total', lambda: todos('SELECT COUNT(*) AS n, COUNT(pagina) AS com_pagina FROM mapa_buscas'))
    secao('mapa_sem_pagina', lambda: todos("""SELECT consulta, cluster, tipo_pagina, intencao, prioridade, impressoes_28d
                                              FROM mapa_buscas WHERE pagina IS NULL ORDER BY prioridade DESC,
                                              impressoes_28d DESC NULLS LAST LIMIT 30"""))
    secao('lotes', lambda: todos('SELECT * FROM conteudo_lotes ORDER BY criado_em DESC LIMIT 15'))

    # ---- funil de assinaturas (prompt v2) ----
    def funil_ultimo():
        c.execute("""SELECT janela, canal, numeros, gargalo, motivo, insuficiente, data FROM funil_diagnostico
                     WHERE data = (SELECT MAX(data) FROM funil_diagnostico) ORDER BY janela, canal = 'total' DESC, canal""")
        saida = {}
        for r in c.fetchall():
            n = r['numeros'] if isinstance(r['numeros'], dict) else json.loads(r['numeros'])
            saida.setdefault(r['janela'], []).append(dict(n, canal=r['canal'], gargalo=r['gargalo'], motivo=r['motivo'],
                                                          insuficiente=r['insuficiente'], data=r['data']))
        return saida
    secao('funil', funil_ultimo)
    secao('funil_meta', lambda: todos('SELECT * FROM funil_meta ORDER BY data DESC LIMIT 1'))
    # tráfego ao lado do funil (prompt v2): meta 30/60/90 por canal, semana a
    # semana, páginas que mais trazem visitante qualificado
    import funil as _funil
    secao('trafego_meta', lambda: todos("""SELECT * FROM funil_meta_trafego
                                           WHERE inicio = (SELECT MIN(inicio) FROM funil_meta_trafego)
                                           ORDER BY marco, canal"""))
    secao('trafego_semanal', lambda: _funil.trafego_semanal(c, 8))

    def paginas_que_trazem():
        medidas = todos("""SELECT props->>'lp' AS pagina, COUNT(*) AS n, true AS medido FROM eventos
                           WHERE nome = 'visitante_qualificado' AND criado_em > now() - interval '28 days'
                           GROUP BY 1 ORDER BY 2 DESC LIMIT 15""")
        if sum(r['n'] for r in medidas) >= 50:
            return medidas
        return todos(f"""SELECT path AS pagina, COUNT(*) AS n, false AS medido FROM pageviews
                         WHERE entrada AND NOT is_bot AND COALESCE(robo, '') = '' AND created_at > now() - interval '28 days'
                           AND path ~ %s AND {_funil.SQL_CANAL_PAGEVIEW} <> 'direto'
                         GROUP BY 1 ORDER BY 2 DESC LIMIT 15""", (_funil.PAGINAS_ICP.pattern,))
    secao('trafego_paginas', paginas_que_trazem)
    secao('funil_politica', lambda: todos("SELECT resultado FROM conteudo_execucoes WHERE etapa = 'politica_ondas'"))
    secao('funil_mudancas', lambda: todos('SELECT em, area, mudanca, hipotese, metrica FROM funil_mudancas ORDER BY em DESC LIMIT 30'))
    secao('contatar', lambda: todos("""SELECT id, tipo, email, empresa, motivo, prioridade, assunto, mensagem, status, criado_em
                                       FROM contatos_humanos WHERE status = 'pendente'
                                       ORDER BY prioridade DESC, criado_em LIMIT 60"""))
    def prospects_do_dia():
        """Retornos devidos (D+2/D+5/D+10) e os primeiros toques do dia até a
        cadência do ritmo (20/dia; 30 com o tráfego abaixo da meta)."""
        import jobs_crescimento as jobs
        toques = int(jobs.ritmo_atual(c).get('toques_dia') or 20)
        feitos = todos("SELECT COUNT(*) AS n FROM prospects WHERE passo = 1 AND atualizado_em >= current_date")[0]['n']
        d['cadencia'] = {'toques_dia': toques, 'feitos_hoje': feitos}
        retornos = todos("""SELECT * FROM prospects WHERE status = 'enviado' AND passo < 4 AND proximo_em <= now()
                            ORDER BY proximo_em, encaixe DESC LIMIT 60""")
        return retornos + todos("SELECT * FROM prospects WHERE status = 'novo' ORDER BY encaixe DESC, id LIMIT %s",
                                (max(0, toques - feitos),))
    secao('prospects', prospects_do_dia)
    secao('prospects_resumo', lambda: todos("""SELECT status, COUNT(*) AS n FROM prospects GROUP BY 1 ORDER BY 2 DESC"""))
    secao('parcerias', lambda: todos('SELECT * FROM parcerias ORDER BY status = \'novo\' DESC, tipo, nome'))
    secao('custo_mes', lambda: todos("""SELECT COALESCE(SUM(custo_usd), 0) AS usd, COALESCE(SUM(concluidos), 0) AS paginas
                                        FROM conteudo_lotes WHERE criado_em >= date_trunc('month', now())"""))
    return d


def receita_por_cluster(c, mapa_paginas):
    c.execute("""SELECT us.first_touch->>'lp' AS lp_primeiro, us.last_touch->>'lp' AS lp_ultimo,
                        COALESCE((e.props->>'valor')::numeric, 0) AS valor
                 FROM eventos e JOIN users us ON us.id = e.user_id
                 WHERE e.nome = 'payment_succeeded' AND e.criado_em > now() - interval '180 days'""")
    por = {}
    for r in c.fetchall():
        for chave, lp in (('primeiro', r['lp_primeiro']), ('ultimo', r['lp_ultimo'])):
            cl = cluster_da_url(lp or '/', mapa_paginas)
            x = por.setdefault(cl, {'cluster': cl, 'primeiro': 0.0, 'ultimo': 0.0})
            x[chave] += float(r['valor'] or 0)
    return sorted(por.values(), key=lambda x: -(x['primeiro'] + x['ultimo']))


def montar_trafego(funil, dados, hoje=None):
    """Tráfego real (30 dias, por canal) × meta do marco vigente, e a tabela
    base × metas 30/60/90 × real por canal."""
    linhas = dados.get('trafego_meta') or []
    if not linhas:
        return None, []
    import datetime as _dt
    real = {x['canal']: x.get('qualificados') or 0 for x in (dados.get('funil') or {}).get(30, [])}
    trafego = funil.status_trafego(linhas, real, linhas[0]['inicio'], hoje or _dt.date.today())
    por = {}
    for x in linhas:
        por.setdefault(x['canal'], {'base': x['base'], 'estimativa': x['estimativa']})[x['marco']] = x['meta']
    tabela = []
    for canal, nome in funil.CANAIS_TRAFEGO:
        x = por.get(canal, {})
        meta_marco = x.get(trafego['marco']) or 0
        tabela.append({'canal': canal, 'nome': nome, 'base': x.get('base', 0), 'm30': x.get(30), 'm60': x.get(60),
                       'm90': x.get(90), 'real': real.get(canal, 0),
                       'pct': (real.get(canal, 0) / meta_marco) if meta_marco else None})
    trafego['estimativa'] = any(x.get('estimativa') for x in por.values())
    return trafego, tabela


def canais_que_crescem(funil, semanas):
    """Última semana completa × a anterior, por canal (a semana corrente fica de fora)."""
    if len(semanas) < 3:
        return []
    agora, antes = semanas[-2], semanas[-3]
    return sorted(({'nome': nome, 'agora': agora.get(c, 0), 'antes': antes.get(c, 0),
                    'dif': agora.get(c, 0) - antes.get(c, 0)} for c, nome in funil.CANAIS_TRAFEGO),
                  key=lambda x: -x['dif'])


def registrar(m, consultar):
    app = m.app

    @app.route('/admin/crescimento')
    @m.admin_required
    def admin_crescimento():
        import canal_direto
        import funil
        filtro = {k: request.args.get(k) for k in ('tipo', 'cluster', 'isca') if request.args.get(k)}
        dados = consultar(lambda c: dados_painel(c, filtro), {}) or {}
        segs = {s['slug']: s['label'] for s in m.CNAE_B2B}
        for p in dados.get('prospects') or []:
            cidade = m.nome_municipio(p['municipio'], p['uf']) if p.get('municipio') else p.get('uf')
            msgs = canal_direto.mensagens(p, segs.get(p['segmento']), cidade, m.app.secret_key)
            i = min(int(p.get('passo') or 0), 3)
            p['msg_whatsapp'] = msgs['whatsapp'][i]
            p['msg_email'] = msgs['email'][i]
            p['msg_linkedin'] = msgs['linkedin'][i]
            p['cidade'] = cidade
            # envio em 1 clique: abre o WhatsApp/e-mail com o texto pronto; você confere e envia
            p['link_whatsapp'] = canal_direto.link_whatsapp(p.get('telefone'), p['msg_whatsapp'])
            p['link_email'] = canal_direto.link_email(p.get('email'), *p['msg_email'])
            p['link_linkedin'] = canal_direto.link_linkedin(p)
        for r in dados.get('contatar') or []:
            r['mensagem'] = canal_direto.assinar(r.get('mensagem') or '')
            r['link_email'] = canal_direto.link_email(r.get('email'), r.get('assunto') or 'TurboVenda', r['mensagem'])
        for r in dados.get('parcerias') or []:
            r['mensagem'] = canal_direto.assinar(r.get('mensagem') or '')
        pol = {}
        if dados.get('funil_politica'):
            try:
                pol = json.loads(dados['funil_politica'][0]['resultado'])
            except Exception:
                pol = {}
        trafego, tabela_trafego = montar_trafego(funil, dados)
        return m.render_template('admin_crescimento.html', d=dados, filtro=filtro, tipos=cfg.TIPOS_PAGINA,
                                 clusters=cfg.CLUSTERS, iscas=iscas.ISCAS, refs=funil.REFERENCIAS,
                                 ativacao=funil.ATIVACAO, politica=pol, base_legal=canal_direto.BASE_LEGAL,
                                 amostra_min=funil.AMOSTRA_MIN, trafego=trafego, tabela_trafego=tabela_trafego,
                                 ritmo=pol.get('ritmo') or funil.ritmo(False), canais_trafego=funil.CANAIS_TRAFEGO,
                                 pesos=funil.PESOS_PLANO, tarefas=TAREFAS_DONO,
                                 crescem=canais_que_crescem(funil, dados.get('trafego_semanal') or []))

    @app.route('/admin/crescimento/prospect', methods=['POST'])
    @m.admin_required
    def admin_crescimento_prospect():
        import canal_direto
        status = request.form.get('status', '')
        pid = int(request.form.get('id') or 0)
        if status == 'optout':
            return acao(lambda c: canal_direto.registrar_saida(c, pid))
        if status not in ('enviado', 'respondeu', 'demo', 'teste', 'pagante', 'descartado'):
            return voltar('/admin/crescimento#canal')
        return acao(lambda c: canal_direto.avancar(c, pid, status))

    @app.route('/admin/crescimento/contato', methods=['POST'])
    @m.admin_required
    def admin_crescimento_contato():
        status = request.form.get('status', '')
        if status not in ('enviado', 'respondeu', 'descartado', 'pendente'):
            return voltar('/admin/crescimento#contatar')
        return acao(lambda c: c.execute("""UPDATE contatos_humanos SET status = %s,
                                           contatado_em = CASE WHEN %s = 'enviado' THEN now() ELSE contatado_em END
                                           WHERE id = %s""", (status, status, int(request.form.get('id') or 0))))

    @app.route('/admin/crescimento/parceria', methods=['POST'])
    @m.admin_required
    def admin_crescimento_parceria():
        status = request.form.get('status', '')
        if status not in ('novo', 'contatado', 'respondeu', 'fechado', 'descartado'):
            return voltar('/admin/crescimento#parcerias')
        return acao(lambda c: c.execute('UPDATE parcerias SET status = %s, atualizado_em = now() WHERE id = %s',
                                        (status, int(request.form.get('id') or 0))))

    def voltar(destino):
        """Pedido inválido: o Prospecta (chave de serviço) recebe JSON; o navegador, o painel."""
        if m._servico_ok():
            return jsonify({'ok': False, 'error': 'pedido inválido'}), 400
        return redirect(destino)

    def acao(fn):
        def gravar(c):
            fn(c)
            c.connection.commit()
            return True
        gravou = consultar(gravar, False)
        if m._servico_ok():   # o Prospecta mostra se gravou ou não
            return jsonify({'ok': bool(gravou)}), (200 if gravou else 503)
        return redirect(request.referrer or '/admin/crescimento')

    @app.route('/admin/crescimento/pagina', methods=['POST'])
    @m.admin_required
    def admin_crescimento_pagina():
        url, op = request.form.get('url', ''), request.form.get('op', '')
        novo = {'aprovar': 'aprovada', 'recusar': 'recusada', 'despublicar': 'pausada', 'publicar': 'publicada'}.get(op)
        if not novo or not url.startswith('/'):
            return voltar('/admin/crescimento')

        def f(c):
            if novo == 'publicada':
                c.execute("""UPDATE conteudo_paginas SET status = 'publicada', publicado_em = COALESCE(publicado_em, now()),
                             atualizado_em = now() WHERE url = %s""", (url,))
            else:
                c.execute('UPDATE conteudo_paginas SET status = %s, atualizado_em = now() WHERE url = %s', (novo, url))
            cfg.anotar(c, 'revisao', f'{op}: {url}')
        return acao(f)

    @app.route('/admin/crescimento/ver')
    @m.admin_required
    def admin_crescimento_ver():
        """Prévia de uma página em revisão (não publicada)."""
        url = request.args.get('url', '')

        def ler(c):
            return cm.pagina(c, url, so_publicada=False)
        p = consultar(ler)
        if not p:
            return m.render_template('404.html'), 404
        p = dict(p)
        for k in ('faq', 'fontes', 'extra'):
            if isinstance(p.get(k), str):
                p[k] = json.loads(p[k])
        return m.render_template('admin_previa.html', p=p)

    @app.route('/admin/crescimento/onda', methods=['POST'])
    @m.admin_required
    def admin_crescimento_onda():
        """Onda manual com a mesma política do funil da onda automática: o
        botão não pode furar T2/T3 (antes publicaria as 7 mil programáticas)."""
        import funil
        import jobs_crescimento as jobs

        def publicar(c):
            pol = jobs.politica_atual(c)
            teto = {t: pol['T2_limite_semana'] for t, e in funil.ESTAGIO_DO_TIPO.items()
                    if e == 'T2' and pol.get('T2_limite_semana')}
            return cm.publicar_onda(c, limite_total=int(request.form.get('limite') or 400),
                                    tipos=funil.tipos_liberados(pol), teto_tipo=teto)
        return acao(publicar)

    @app.route('/admin/crescimento/retomar', methods=['POST'])
    @m.admin_required
    def admin_crescimento_retomar():
        tipo = request.form.get('tipo', '')
        return acao(lambda c: (c.execute('DELETE FROM conteudo_pausas WHERE tipo = %s', (tipo,)),
                               cfg.anotar(c, 'pausa', f'Tipo {tipo} retomado manualmente')))

    @app.route('/admin/crescimento/alvo', methods=['POST'])
    @m.admin_required
    def admin_crescimento_alvo():
        status = request.form.get('status', '')
        if status not in ('novo', 'contatado', 'respondeu', 'conseguido', 'recusado', 'descartado'):
            return voltar('/admin/crescimento#links')
        return acao(lambda c: c.execute('UPDATE alvos_link SET status = %s, atualizado_em = now() WHERE id = %s',
                                        (status, int(request.form.get('id') or 0))))

    @app.route('/admin/crescimento/distribuicao', methods=['POST'])
    @m.admin_required
    def admin_crescimento_distribuicao():
        status = request.form.get('status', '')
        if status not in ('rascunho', 'aprovado', 'publicado', 'descartado'):
            return voltar('/admin/crescimento#distribuicao')
        return acao(lambda c: c.execute('UPDATE fila_distribuicao SET status = %s WHERE id = %s',
                                        (status, int(request.form.get('id') or 0))))
