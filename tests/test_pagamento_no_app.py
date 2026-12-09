# -*- coding: utf-8 -*-
"""Ação tv-pagamento-no-app (ciclo 08/12/2026): o pagamento mora dentro do
app. Cabeçalho do teste com os dias e o botão de assinar, chamada depois do
aha, teste vencido sempre na tela de planos (com paywall_viewed e a rota de
onde veio), link dos e-mails assinado e com prazo, e a origem de cada
checkout_started."""
import datetime as dt
import os
import sys

import pytest

if not os.environ.get('DATABASE_URL'):
    pytest.skip('precisa de DATABASE_URL (mesmo falsa) para importar o app', allow_module_level=True)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import app  # noqa: E402
import emails_funil as ef  # noqa: E402
import oferta  # noqa: E402

AGORA = dt.datetime.now()


def _conta(**k):
    u = {'id': 7, 'email': 'c7@empresa.com.br', 'empresa_nome': 'ACME', 'schema_name': 'emp_7',
         'plano': 'trial', 'plano_expira': AGORA + dt.timedelta(days=5, hours=2), 'ativo': True}
    u.update(k)
    return u


@pytest.fixture
def eventos(monkeypatch):
    evs = []
    monkeypatch.setattr(app, '_evento', lambda nome, uid=None, **p: evs.append((nome, uid, p)))
    return evs


@pytest.fixture
def logado(monkeypatch):
    monkeypatch.setattr(app, '_sessao_valida', lambda uid, v: True)
    c = app.app.test_client()
    with c.session_transaction() as s:
        s['user_id'] = 7
    return c


# --- cabeçalho do teste ------------------------------------------------------

def test_cabecalho_mostra_dias_que_faltam_e_a_oferta(monkeypatch):
    monkeypatch.setattr(app, '_ja_pagou', lambda uid: False)
    info = app._info_teste(_conta())
    assert info['dias'] == 6 and info['oferta'] is True and 'cobranca' not in info
    monkeypatch.setattr(app, '_ja_pagou', lambda uid: True)
    assert app._info_teste(_conta())['oferta'] is False
    # último dia: nunca "faltam 0 dias"
    assert app._info_teste(_conta(plano_expira=AGORA + dt.timedelta(hours=3)))['dias'] == 1
    # sem teste em andamento: nada de cabeçalho
    assert app._info_teste(_conta(plano_expira=AGORA - dt.timedelta(hours=1))) is None
    assert app._info_teste(_conta(plano='starter')) is None
    assert app._info_teste(None) is None


def test_cabecalho_leva_ao_checkout_com_origem():
    with app.app.test_request_context('/'):
        html = app.render_template('_cabecalho_teste.html',
                                   teste={'dias': 4, 'oferta': True, 'expira': '12/12'})
    assert 'faltam 4 dias' in html and '(até 12/12)' in html
    assert 'href="/assinar?plano=starter&amp;origem=cabecalho"' in html
    assert 'Assinar com 50% no 1º pagamento' in html
    with app.app.test_request_context('/'):
        html = app.render_template('_cabecalho_teste.html',
                                   teste={'dias': 1, 'oferta': False, 'expira': '12/12'})
    assert 'último dia' in html and 'Assinar o TurboVenda' in html
    with app.app.test_request_context('/'):
        assert not app.render_template('_cabecalho_teste.html', teste=None).strip()


# --- chamada depois do aha -----------------------------------------------------

def test_chamada_aparece_logo_depois_do_aha():
    agora = dt.datetime(2026, 12, 8, 12, tzinfo=dt.timezone.utc)
    assert app._aha_recente('trial', True, 3, None, agora)                          # lead na cota já é aha
    assert app._aha_recente('trial', True, 3, agora - dt.timedelta(days=2), agora)
    assert not app._aha_recente('trial', True, 3, agora - dt.timedelta(days=4), agora)
    assert not app._aha_recente('trial', True, 0, None, agora)                      # sem lead, sem aha
    assert not app._aha_recente('starter', True, 3, None, agora)                    # já assinou


# --- teste vencido: toda página logada vai à tela de planos ----------------------

def test_teste_vencido_vai_para_a_tela_de_planos_com_a_rota(monkeypatch, logado):
    monkeypatch.setattr(app, '_bloqueio_painel', lambda uid: 'vencido')
    r = logado.get('/configurar')
    assert r.status_code == 302 and '/trial-expirado?de=config_page' in r.headers['Location']
    r = logado.get('/dashboard')
    assert r.status_code == 302 and 'de=dashboard' in r.headers['Location']
    # API segue respondendo (o robô e a cota barram o que precisa), nada de redirecionar
    monkeypatch.setattr(app, 'get_stats', lambda schema: {'ok': 1})
    monkeypatch.setattr(app, '_get_schema', lambda: 'emp_7')
    assert logado.get('/api/robo/stats').status_code == 200


def test_tela_do_teste_vencido_registra_paywall_com_origem(monkeypatch, logado, eventos):
    monkeypatch.setattr(app, '_bloqueio_painel', lambda uid: 'vencido')
    monkeypatch.setattr(app, 'get_current_user', lambda: _conta(plano_expira=AGORA - dt.timedelta(days=1)))
    monkeypatch.setattr(app, '_amostra_leads', lambda schema: [])
    monkeypatch.setattr(app, '_ja_pagou', lambda uid: False)
    monkeypatch.setattr(app, '_conn', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('sem banco')))
    r = logado.get('/trial-expirado?de=config_page')
    html = r.get_data(as_text=True)
    assert r.status_code == 200 and 'Seu teste acabou' in html and 'Pagar R$ 48,50 com Pix' in html
    assert 'Voltar ao painel' not in html            # vencido não tem painel para voltar
    vistos = [p for n, _, p in eventos if n == 'paywall_viewed']
    assert vistos == [{'origem': 'vencido', 'plano': 'starter', 'rota': 'config_page'}]


def test_bloqueio_nao_tranca_quem_esta_em_dia(monkeypatch):
    class Banco:
        def __init__(self, linha):
            self.linha = linha

        def cursor(self):
            return self

        def execute(self, sql, params=None):
            pass

        def fetchone(self):
            return self.linha

        def close(self):
            pass
    for linha, esperado in ((_conta(plano_expira=AGORA - dt.timedelta(minutes=5)), 'vencido'),
                            (_conta(), None),
                            (_conta(plano='starter', plano_expira=AGORA - dt.timedelta(days=9)), None),
                            (None, None)):
        monkeypatch.setattr(app, '_conn', lambda *a, _l=linha, **k: Banco(_l))
        assert app._bloqueio_painel(7) == esperado
    # banco fora do ar: não tranca ninguém por engano
    monkeypatch.setattr(app, '_conn', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('fora')))
    assert app._bloqueio_painel(7) is None


# --- origem do checkout ------------------------------------------------------------

def test_origem_do_checkout_so_com_caracteres_seguros():
    assert app._origem_limpa('cabecalho') == 'cabecalho'
    assert app._origem_limpa('Email_2dias<script>') == 'email_2diasscript'
    assert app._origem_limpa('', 'painel') == 'painel' and app._origem_limpa(None, 'pagar') == 'pagar'
    assert len(app._origem_limpa('a' * 99)) == 40


def test_checkout_started_leva_a_origem(monkeypatch, logado, eventos):
    monkeypatch.setattr(app, 'MP_ACCESS_TOKEN', 'teste')
    monkeypatch.setattr(app, '_bloqueio_painel', lambda uid: None)
    monkeypatch.setattr(app, 'get_current_user', lambda: _conta())
    monkeypatch.setattr(app, '_ja_pagou', lambda uid: False)

    class Resposta:
        status_code = 201

        def json(self):
            return {'id': 123, 'status': 'pending', 'point_of_interaction': {
                'transaction_data': {'qr_code': 'x', 'qr_code_base64': 'y'}}}
    import requests
    enviados = []
    monkeypatch.setattr(requests, 'post', lambda url, **k: enviados.append(k.get('json')) or Resposta())
    monkeypatch.setattr(app, '_mp_aplicar', lambda pay, uid=None, **k: ('pending', None))
    logado.post('/api/pagamento/pix', json={'plano': 'starter', 'origem': 'aha'})
    iniciados = [p for n, _, p in eventos if n == 'checkout_started']
    assert iniciados and iniciados[0]['origem'] == 'aha' and iniciados[0]['metodo'] == 'pix'
    # a referência que o Prospecta usa para reconhecer a venda não muda
    assert enviados and enviados[0]['external_reference'] == 'user_7_starter'


# --- e-mails: botão direto no pagamento, com prazo ------------------------------------

def test_emails_do_fim_do_teste_levam_ao_pagamento_assinado():
    url = f"https://www.turbovenda.com.br/pagar/{oferta.token_pagar('s', 7)}?plano=starter&origem=email_2dias"
    r = {'validos': 12, 'cnpj': 3, 'decisor': 1}
    for modelo in (ef.email_2dias, ef.email_acabou):
        assunto, html = modelo('ACME', r, dt.datetime(2026, 12, 20, 15), 'https://www.turbovenda.com.br', 97.0,
                               url_pagar=url)
        assert f'href="{url}"' in html
        assert 'sem pedir senha por 7 dias' in html
    # sem link assinado (ex.: chave ausente), cai em /assinar, que pede o login
    _, html = ef.email_2dias('ACME', r, dt.datetime(2026, 12, 20, 15), 'https://www.turbovenda.com.br', 97.0)
    assert 'href="https://www.turbovenda.com.br/assinar"' in html and 'sem pedir senha' not in html
