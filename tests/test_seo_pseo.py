# -*- coding: utf-8 -*-
"""Guarda de SEO das páginas programáticas (/empresas): as ~10 mil páginas
que trazem a maior parte do tráfego do Google.

Usa o modo de desenvolvimento do app (PSEO_SQLITE) com a base sintética do
`cnpj_ingest.py --sample`: renderiza tudo o que está no sitemap e confere
título, descrição, canonical, robots, JSON-LD, H1 e lastmod.
"""
import os
import re
import subprocess
import sys

import pytest

RAIZ = os.path.join(os.path.dirname(__file__), '..')
sys.path.insert(0, RAIZ)

if not os.environ.get('DATABASE_URL'):
    # O app sai na importação sem DATABASE_URL; o CI roda este arquivo num
    # passo próprio, com um endereço de banco que não existe (ver ci.yml)
    pytest.skip('DATABASE_URL não definido', allow_module_level=True)

import app as A  # noqa: E402
from tests.test_seo import _extrair  # noqa: E402

BASE = 'https://www.turbovenda.com.br'


@pytest.fixture(scope='module')
def client(tmp_path_factory, request):
    base = str(tmp_path_factory.mktemp('pseo') / 'pseo.sqlite')
    env = {k: v for k, v in os.environ.items() if k != 'DATABASE_URL'}
    subprocess.run([sys.executable, os.path.join(RAIZ, 'scripts', 'cnpj_ingest.py'),
                    '--sample', '--sqlite', base], env=env, check=True,
                   capture_output=True)
    mp = pytest.MonkeyPatch()
    request.addfinalizer(mp.undo)
    mp.setattr(A, '_PSEO_SQLITE', base)
    # A base sintética tem poucas empresas por cidade: baixa os limiares para
    # que todos os tipos de página entrem no sitemap
    mp.setattr(A, 'PSEO_MIN_EMPRESAS', 2)
    mp.setattr(A, 'PSEO_MIN_INDEX', 3)
    mp.setattr(A, 'PSEO_ESTADO_INDEX', 3)
    mp.setattr(A, 'PSEO_CIDADE_HUB_INDEX', 1)
    A._pseo_cache['data'] = None
    A._pseo_base_cache['em'] = 0.0
    request.addfinalizer(lambda: A._pseo_cache.update(data=None))
    A.app.config['TESTING'] = True
    A.limiter.enabled = False
    with A.app.test_client() as c:
        yield c


@pytest.fixture(scope='module')
def sitemap_programatico(client):
    r = client.get('/sitemap-empresas-1.xml')
    assert r.status_code == 200
    xml = r.get_data(as_text=True)
    urls = re.findall(r'<loc>([^<]+)</loc>', xml)
    datas = re.findall(r'<lastmod>([^<]+)</lastmod>', xml)
    return urls, datas


def test_sitemap_tem_todos_os_tipos_e_lastmod_real(sitemap_programatico):
    urls, datas = sitemap_programatico
    caminhos = [u.replace(BASE, '') for u in urls]
    assert any(re.match(r'^/empresas/[^/]+$', c) for c in caminhos)
    assert any('/estado/' in c for c in caminhos)
    assert any(c.startswith('/empresas/cidade/') for c in caminhos)
    assert any(re.match(r'^/empresas/(?!cidade/)[^/]+/(?!estado)[^/]+$', c) for c in caminhos)
    # lastmod = data da base (abertura mais recente), igual em todas, nunca o futuro
    assert datas and len(set(datas)) == 1 and re.match(r'^\d{4}-\d{2}-\d{2}$', datas[0])
    assert datas[0] <= A._dt.date.today().isoformat()


def test_paginas_do_sitemap_prontas_para_indexar(client, sitemap_programatico):
    urls, _ = sitemap_programatico
    titulos = {}
    for url in urls:
        r = client.get(url.replace(BASE, ''))
        assert r.status_code == 200, url
        d = _extrair(r.get_data(as_text=True))
        assert d['title'] and len(d['title']) <= A.TITULO_MAX, (url, d['title'])
        assert d['description'] and len(d['description']) <= A.DESCRICAO_MAX, url
        assert d['canonical'] == url, (url, d['canonical'])
        assert 'noindex' not in d['robots'], url
        assert d['h1'] == 1, url
        for bloco in d['ld']:
            A.json.loads(bloco)
        titulos.setdefault(d['title'], []).append(url)
    assert not {t: u for t, u in titulos.items() if len(u) > 1}


def test_pagina_antiga_da_lista_volta_para_a_canonica(client, sitemap_programatico):
    """A lista paginada com telefone saiu (ciclo tv-paginas-vendedor): o
    endereço antigo ?pagina=N vai, com 301, para a página do segmento x cidade."""
    urls, _ = sitemap_programatico
    url = next(u for u in urls if re.match(rf'^{BASE}/empresas/(?!cidade/)[^/]+/(?!estado)[^/]+$', u))
    r = client.get(url.replace(BASE, '') + '?pagina=2')
    assert r.status_code == 301
    assert r.headers['Location'].endswith(url.replace(BASE, ''))


def test_combinacao_inexistente_da_404(client):
    assert client.get('/empresas/segmento-que-nao-existe/cidade-xx').status_code == 404


def test_cta_leva_segmento_e_cidade_ao_cadastro(client, sitemap_programatico):
    """Quem clica numa página de segmento × cidade chega ao cadastro com o
    alvo, e a conta nasce com o robô buscando exatamente aquelas empresas."""
    urls, _ = sitemap_programatico
    url = next(u for u in urls if re.match(rf'^{BASE}/empresas/(?!cidade/)[^/]+/(?!estado)[^/]+$', u))
    seg_slug, mun_slug = url.replace(BASE + '/empresas/', '').split('/')
    html = client.get(url.replace(BASE, '')).get_data(as_text=True)
    assert 'data-cta="pseo-baixe-topo"' in html and 'data-cta="pseo-rodape"' in html
    assert f'alvo={seg_slug}&amp;cidade={mun_slug}' in html

    alvo = A._alvo_pseo(seg_slug, mun_slug)
    assert alvo and alvo['seg_slug'] == seg_slug and alvo['n'] >= A.PSEO_MIN_EMPRESAS
    cadastro = client.get(f'/cadastro?alvo={seg_slug}&cidade={mun_slug}').get_data(as_text=True)
    assert 'Seu robô começa por' in cadastro and alvo['municipio'] in cadastro
    assert f'name="alvo" value="{seg_slug}"' in cadastro

    termos = A._termos_do_alvo(alvo)
    assert len(termos) == len(set(termos)) >= 10
    assert all(alvo['municipio'] in t or alvo['uf'] in t for t in termos)
    # alvo inválido não quebra o cadastro
    assert A._alvo_pseo('nao-existe', mun_slug) is None
    assert 'Seu robô começa por' not in client.get('/cadastro?alvo=x&cidade=y').get_data(as_text=True)


def _combos(urls):
    return [u for u in urls if re.match(rf'^{BASE}/empresas/(?!cidade/)[^/]+/(?!estado)[^/]+$', u)]


def _contatos_da_base(client, url):
    """Telefones e e-mails da base sintética para o segmento x cidade da URL."""
    import sqlite3
    seg_slug, mun_slug = url.replace(BASE + '/empresas/', '').split('/')
    combo = A._pseo_agg()['combos'][(seg_slug, mun_slug)]
    conn = sqlite3.connect(A._PSEO_SQLITE)
    try:
        linhas = conn.execute(
            'SELECT telefone, telefone2, email FROM empresas_publicas '
            'WHERE cnae_principal = ? AND municipio = ? AND uf = ?',
            (combo['cnae'], combo['municipio_db'], combo['uf'])).fetchall()
    finally:
        conn.close()
    return combo, {v for linha in linhas for v in linha if v}


def test_pagina_publica_nunca_mostra_telefone_nem_email(client, sitemap_programatico):
    """LGPD: a página pública mostra só contagens e nomes de empresas."""
    urls, _ = sitemap_programatico
    vistos = 0
    for url in _combos(urls):
        combo, contatos = _contatos_da_base(client, url)
        if not contatos:
            continue
        html = client.get(url.replace(BASE, '')).get_data(as_text=True)
        for valor in contatos:
            assert valor not in html, (url, valor)
            so_digitos = re.sub(r'\D', '', valor)
            if '@' not in valor and len(so_digitos) >= 10:
                assert so_digitos not in html, (url, valor)
        assert 'tel:' not in html and 'mailto:' not in html
        vistos += 1
    assert vistos, 'a base sintética deveria ter contato em alguma combinação'


def test_pagina_fala_com_quem_vende(client, sitemap_programatico):
    """Título, H1 e botão para quem prospecta; número único da página."""
    urls, _ = sitemap_programatico
    url = _combos(urls)[0]
    html = client.get(url.replace(BASE, '')).get_data(as_text=True)
    d = _extrair(html)
    combo = A._pseo_agg()['combos'][tuple(url.replace(BASE + '/empresas/', '').split('/'))]
    assert re.search(r'<h1>Lista de .+ em .+ para prospecção</h1>', html)
    assert d['title'].startswith('Lista de ') or d['title'].endswith(combo['municipio'])
    assert 'O mercado em números' in html and 'ª' in html      # posição da cidade no estado
    assert re.search(r'Baixe \d+ contatos? grátis|Testar grátis com estas empresas', html)
    textos = set()
    for u in _combos(urls)[:6]:
        h = client.get(u.replace(BASE, '')).get_data(as_text=True)
        textos.add(re.search(r'<div class="intro">(.*?)</div>', h, re.S).group(1))
    assert len(textos) == len(_combos(urls)[:6])                   # nada de página igual


def test_cadastro_entrega_a_primeira_busca(client, sitemap_programatico, monkeypatch):
    """O que a página promete ("Baixe N contatos") é o que entra no painel:
    só empresa (sem MEI), só contato próprio (sem telefone de contador)."""
    urls, _ = sitemap_programatico
    for url in _combos(urls):
        seg_slug, mun_slug = url.replace(BASE + '/empresas/', '').split('/')
        alvo = A._alvo_pseo(seg_slug, mun_slug)
        if alvo['contatos']:
            break
    else:
        pytest.fail('nenhuma combinação com contato na base sintética')
    gravados = []

    class Banco:
        def cursor(self):
            return self

        def execute(self, sql, params=None):
            gravados.append((' '.join(sql.split()), params))

        def fetchone(self):
            return {'id': len(gravados)}

        def commit(self):
            pass

        def close(self):
            pass
    monkeypatch.setattr(A, '_conn', lambda *a, **k: Banco())
    assert A._entregar_primeira_busca('emp_9', alvo) == alvo['contatos'] <= 20
    leads = [p for s, p in gravados if s.startswith('INSERT INTO empresas')]
    assert len(leads) == alvo['contatos']
    for p in leads:
        assert p[8] or p[10]                                         # telefone ou e-mail
        assert p[11] == 'receita'
        assert not A._primeira_busca.e_pessoa(p[1])
    assert [s for s, _ in gravados if s.startswith('INSERT INTO logs')]
    assert A._entregar_primeira_busca('publico; drop', alvo) == 0    # schema inválido não grava
