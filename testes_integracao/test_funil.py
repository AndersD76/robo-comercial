# -*- coding: utf-8 -*-
"""Funil de assinaturas, ativação e canal direto contra PostgreSQL real
(dados sintéticos)."""
import json

import app as A
import ativacao
import canal_direto
import funil
from conftest import cliente_logado, sql


def _exec(*cmds):
    conn = A._conn()
    try:
        c = conn.cursor()
        for cmd in cmds:
            if isinstance(cmd, tuple):
                c.execute(*cmd)
            else:
                c.execute(cmd)
        conn.commit()
    finally:
        conn.close()


def test_funil_mede_ativacao_e_fila_de_contato_humano():
    _, uid, schema, _ = cliente_logado(email='funil.sintetico@exemplo.com.br')
    _exec(A._TRAF_SQL)
    # 55 leads com contato, 1 contatado; o robô buscou
    _exec(*[(f"INSERT INTO {schema}.empresas (nome_fantasia, telefone, email, status) VALUES (%s, %s, %s, %s)",
             (f'Empresa {i}', f'5199999{i:04d}', f'contato{i}@empresa{i}.com.br', 'contactada' if i == 0 else 'novo'))
            for i in range(55)],
          f"INSERT INTO {schema}.buscas (termo, fonte, resultados) VALUES ('usinagem caxias', 'web', 10)",
          ("UPDATE users SET aha_em = now(), first_touch = %s WHERE id = %s",
           (json.dumps({'lp': '/comparar/econodata-vs-speedio', 'ref': 'www.google.com'}), uid)))
    conn = A._conn()
    try:
        c = conn.cursor()
        c.execute("ALTER TABLE users DROP COLUMN IF EXISTS contato_em")   # banco novo: a ativação roda antes do funil
        ativacao.criar_tabelas(c)
        funil.criar_tabelas(c)
        conn.commit()
        assert ativacao.marcar_contato(c) >= 1
        assert ativacao.montar_fila(c) >= 1
        m = funil.medir(c, 30)
        pol = funil.politica_ondas(c, funil.medir(c, 90))
    finally:
        conn.close()
    assert sql('SELECT contato_em FROM users WHERE id = %s', (uid,))[0]['contato_em'] is not None
    fila = sql("SELECT tipo, prioridade, mensagem FROM contatos_humanos WHERE user_id = %s", (uid,))
    assert any(f['tipo'] == 'cota' and f['prioridade'] >= 80 for f in fila)     # bateu os 50: contato humano
    assert m['total']['cadastros'] >= 1 and m['busca']['cadastros'] >= 1          # canal pelo primeiro toque
    assert m['total']['ativados'] >= 1 and m['total']['taxa_pago']['insuficiente']
    assert pol['T1'] and not pol['T3']                                            # T3 só com dado de T2


def test_canal_direto_gera_prospects_e_respeita_a_saida():
    _exec("""CREATE TABLE IF NOT EXISTS empresas_publicas (cnpj_basico TEXT PRIMARY KEY, razao_social TEXT,
             nome_fantasia TEXT, municipio TEXT, uf TEXT, bairro TEXT, cnae_principal TEXT, porte TEXT,
             data_abertura TEXT, situacao TEXT, telefone TEXT, telefone2 TEXT, email TEXT, socio_nome TEXT,
             socio_cargo TEXT)""",
          *[f"ALTER TABLE empresas_publicas ADD COLUMN IF NOT EXISTS {col} TEXT"
            for col in ('data_abertura', 'situacao', 'telefone', 'telefone2', 'email', 'socio_nome', 'socio_cargo')])
    seg = A.CNAE_B2B[0]
    _exec(*[("INSERT INTO empresas_publicas (cnpj_basico, razao_social, municipio, uf, cnae_principal, porte, "
             "data_abertura, situacao, telefone, email, socio_nome) VALUES (%s, %s, 'CAXIAS DO SUL', 'RS', %s, %s, "
             "'2015-01-01', '02', '5430000000', %s, %s) ON CONFLICT DO NOTHING",
             (f'9{i:07d}', f'SINTETICA {i} LTDA', seg['codigo'], '05' if i % 2 else '03',
              f'compras@sintetica{i}.com.br', 'FULANO DE TAL'))
            for i in range(6)])
    conn = A._conn()
    try:
        c = conn.cursor()
        canal_direto.criar_tabelas(c)
        conn.commit()
        n = canal_direto.gerar(c, [seg], por_segmento=4, limite=500)
        assert n == 4
        assert canal_direto.semear_parcerias(c) >= 15
    finally:
        conn.close()
    p = sql("SELECT * FROM prospects ORDER BY encaixe DESC LIMIT 1")[0]
    assert p['status'] == 'novo' and p['encaixe'] >= 60
    cli = A.app.test_client()
    html = cli.get(f"/descadastrar/{canal_direto.token_saida(p['id'], A.app.secret_key)}").get_data(as_text=True)
    assert 'não vai mais receber mensagens' in html
    assert sql('SELECT status FROM prospects WHERE id = %s', (p['id'],))[0]['status'] == 'optout'
    assert sql("SELECT 1 FROM prospects_saida WHERE chave = %s", (f"cnpj:{p['cnpj_basico']}",))
    conn = A._conn()
    try:
        c = conn.cursor()
        canal_direto.avancar(c, sql("SELECT id FROM prospects WHERE status = 'novo' LIMIT 1")[0]['id'], 'enviado')
        conn.commit()
    finally:
        conn.close()
    enviado = sql("SELECT passo, proximo_em > now() AS futuro FROM prospects WHERE status = 'enviado'")[0]
    assert enviado['passo'] == 1 and enviado['futuro']                          # próximo toque em D+2


def test_ab_so_compara_exposicoes_sem_robo():
    import receita
    _exec(A._TRAF_SQL,
          "DELETE FROM eventos WHERE nome = 'experimento_exposto'",
          # 50 exposições antigas (com robô) e um clique antigo: ficam fora da comparação
          *[("INSERT INTO eventos (nome, props, criado_em) VALUES ('experimento_exposto', %s, now() - interval '3 days')",
             (json.dumps({'exp': 'pseo_cta', 'variante': 'a'}),)) for _ in range(50)],
          *[("INSERT INTO eventos (nome, props) VALUES ('experimento_exposto', %s)",
             (json.dumps({'exp': 'pseo_cta', 'variante': v, 'js': 1}),)) for v in 'aab'])
    _exec("DELETE FROM cta_cliques WHERE cta LIKE 'pseo-topo-%'",
          "INSERT INTO cta_cliques (path, cta, created_at) VALUES ('/empresas/x/y', 'pseo-topo-a', now() - interval '3 days')",
          "INSERT INTO cta_cliques (path, cta) VALUES ('/empresas/x/y', 'pseo-topo-a')")
    conn = A._conn()
    try:
        linhas = {x['v']: x for x in receita.experimentos(conn.cursor())}
    finally:
        conn.close()
    assert linhas['a']['expostos'] == 2 and linhas['b']['expostos'] == 1
    assert linhas['a']['cliques'] == 1                                         # o clique antigo não conta


def test_botao_de_onda_respeita_o_funil():
    import conteudo_motor as cm
    import crescimento as cfg
    conn = A._conn()
    try:
        c = conn.cursor()
        cfg.criar_tabelas(c)
        for url, tipo in (('/comparar/teste-onda-a-vs-b', 'comparativo'), ('/empresas/teste-onda/cidade-rs', 'programatica')):
            cm.salvar(c, url, {'tipo': tipo, 'cluster': 'ferramentas', 'consulta': url, 'titulo': 'T', 'h1': 'T',
                               'resposta': 'R.', 'corpo': '<p>x</p>', 'status': 'aprovada'})
        conn.commit()
    finally:
        conn.close()
    cli = A.app.test_client()
    with cli.session_transaction() as s:
        s['admin_auth'] = True
        s['_csrf'] = 'csrf-onda'
    cli.post('/admin/crescimento/onda', data={'_csrf': 'csrf-onda', 'limite': '400'})
    st = {r['url']: r['status'] for r in sql("SELECT url, status FROM conteudo_paginas WHERE url LIKE '%%teste-onda%%'")}
    assert st['/comparar/teste-onda-a-vs-b'] == 'publicada'
    assert st['/empresas/teste-onda/cidade-rs'] == 'aprovada'                  # T3 espera o funil


def test_painel_mostra_o_funil_e_as_filas():
    feito = A._crescimento_passada(forcar={'funil', 'canal_direto'})
    assert 'funil' in feito
    cli = A.app.test_client()
    with cli.session_transaction() as s:
        s['admin_auth'] = True
    html = cli.get('/admin/crescimento').get_data(as_text=True)
    assert 'Funil de assinaturas' in html and 'Gargalo atual' in html
    assert 'Contatar agora' in html and 'Canal direto' in html and 'Legítimo interesse' in html
    assert 'https://wa.me/55' in html and 'mailto:' in html and 'linkedin.com/search' in html   # envio em 1 clique
    # meta de tráfego 30/60/90 por canal ao lado do funil, com ritmo e cadência
    assert sql('SELECT COUNT(*) AS n FROM funil_meta_trafego')[0]['n'] == 3 * 6
    assert 'Tráfego qualificado × meta' in html and 'Meta 90 dias' in html and 'Semana a semana' in html
    assert 'primeiros toques hoje' in html
    salvo = json.loads(sql("SELECT resultado FROM conteudo_execucoes WHERE etapa = 'politica_ondas'")[0]['resultado'])
    assert salvo['politica']['T2'] and salvo['ritmo']['paginas_dia'] in (50, 100) and 'marco' in salvo['trafego']


def test_ondas_nao_esperam_conversao_e_t3_espera_indexacao():
    import crescimento as cfg
    import funil as f
    conn = A._conn()
    try:
        c = conn.cursor()
        cfg.criar_tabelas(c)
        conn.commit()
        pol = f.politica_ondas(c)
        assert pol['T1'] and pol['T2'] and not pol['T3']                          # sem medida de indexação
        c.execute("""INSERT INTO conteudo_ondas (tipo, paginas, inspecionadas, indexadas, medida_em, publicada_em)
                     VALUES ('satelite', 40, 40, 12, now(), now() - interval '22 days') RETURNING id""")
        onda = c.fetchone()['id']
        for i in range(30):
            c.execute("INSERT INTO conteudo_qualidade (url, aprovado, nota) VALUES (%s, true, 100)", (f'/blog/q-{i}',))
        conn.commit()
        assert not f.politica_ondas(c)['T3']                                     # 30% indexado: espera
        c.execute('UPDATE conteudo_ondas SET indexadas = 30 WHERE id = %s', (onda,))
        conn.commit()
        pol = f.politica_ondas(c, abaixo_meta=True)
        assert pol['T3'] and pol['lote_semana'] == 300                            # 75% indexado e portão aprovando
        c.execute('DELETE FROM conteudo_ondas WHERE id = %s', (onda,))
        c.execute("DELETE FROM conteudo_qualidade WHERE url LIKE '/blog/q-%%'")
        conn.commit()
    finally:
        conn.close()


def test_modelos_do_mapa_sem_duplicar_o_que_existe():
    import conteudo_motor as cm
    import crescimento as cfg
    import mapa_buscas as mb
    conn = A._conn()
    try:
        c = conn.cursor()
        cfg.criar_tabelas(c)
        cm.salvar(c, '/modelos/planilha-de-prospeccao-de-clientes', {
            'tipo': 'modelo', 'cluster': 'prospeccao', 'consulta': 'planilha de prospecção de clientes', 'titulo': 'T',
            'h1': 'T', 'resposta': 'R.', 'corpo': '<p>x</p>', 'status': 'publicada'})
        for q in ('planilha de prospecção de clientes excel', 'roteiro de ligação para prospecção b2b',
                  'roteiro de ligação de prospecção b2b', 'modelo de bolo de cenoura'):
            mb.gravar(c, q, 'teste', impressoes=100)
            c.execute("UPDATE mapa_buscas SET tipo_pagina = 'modelo', pagina = NULL WHERE consulta = %s", (q,))
        alvos = mb.alvos_modelos(c, 10)
        conn.commit()
    finally:
        conn.close()
    consultas = [a['consulta'] for a in alvos]
    assert 'planilha de prospecção de clientes excel' not in consultas            # já existe: reforço, não página
    assert 'modelo de bolo de cenoura' not in consultas                           # fora do ICP
    assert sum('roteiro de ligação' in q for q in consultas) == 1                  # uma página por intenção
    assert all(a['url'].startswith('/modelos/') and a['isca'] for a in alvos)
