# -*- coding: utf-8 -*-
"""Ação tv-ab-cartao: teste grátis com cartão x sem cartão. Desligado por
padrão (EXP_TESTE_CARTAO_PCT=0): ninguém é sorteado e nada muda. Ligado, a
versão "com" cadastra o cartão numa assinatura do Mercado Pago com a 1ª
cobrança no fim do teste, e cancela no app."""
import datetime as dt
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import assinatura_cartao as ac  # noqa: E402
import emails_funil as ef  # noqa: E402

AGORA = dt.datetime(2026, 12, 9, 12, 0)


# --- regras puras (sem app) --------------------------------------------------------

def test_alocacao_padrao_e_desligada():
    assert ac.pct(None) == 0 and ac.pct('') == 0 and ac.pct('abc') == 0
    assert ac.pct('25') == 25 and ac.pct('150') == 100 and ac.pct('-3') == 0
    assert [ac.versao(b, 0) for b in range(100)].count('com') == 0
    assert [ac.versao(b, 30) for b in range(100)].count('com') == 30
    assert [ac.versao(b, 100) for b in range(100)].count('sem') == 0


def test_pedido_de_assinatura_com_a_referencia_do_prospecta():
    inicio = AGORA + dt.timedelta(days=14)
    corpo = ac.corpo_assinatura(7, 'c7@empresa.com.br', 'starter', 'TurboVenda Starter', 48.5, inicio,
                                'https://www.turbovenda.com.br/teste/cartao/volta')
    assert corpo['external_reference'] == 'user_7_starter'       # o Prospecta reconhece a venda por ela
    assert corpo['status'] == 'pending'                          # o cartão é digitado no MP (init_point)
    assert corpo['auto_recurring'] == {'frequency': 1, 'frequency_type': 'months',
                                       'start_date': '2026-12-23T12:00:00.000+00:00',
                                       'transaction_amount': 48.5, 'currency_id': 'BRL'}
    assert ac.dono_da_referencia('user_7_starter') == (7, 'starter')
    assert ac.dono_da_referencia('user_x_starter') == (None, None)
    assert ac.dono_da_referencia('ead-order-3') == (None, None)


def test_primeira_cobranca_no_fim_do_teste_nunca_no_passado():
    fim = AGORA + dt.timedelta(days=14)
    assert ac.inicio_cobranca(fim, AGORA) == fim
    assert ac.inicio_cobranca(AGORA - dt.timedelta(days=1), AGORA) == AGORA + dt.timedelta(hours=1)
    assert ac.inicio_cobranca(None, AGORA) == AGORA + dt.timedelta(hours=1)


def test_bloqueio_do_painel():
    def conta(**k):
        c = {'plano': 'trial', 'plano_expira': AGORA + dt.timedelta(days=3)}
        c.update(k)
        return c
    assert ac.bloqueio(conta(), AGORA) is None                                    # teste sem cartão (hoje)
    assert ac.bloqueio(conta(teste_cartao='com'), AGORA) == 'cartao'              # falta o cartão
    assert ac.bloqueio(conta(teste_cartao='com', mp_assinatura_autorizada_em=AGORA), AGORA) is None
    assert ac.bloqueio(conta(teste_cartao='sem'), AGORA) is None
    vencido = AGORA - dt.timedelta(hours=5)
    assert ac.bloqueio(conta(plano_expira=vencido), AGORA) == 'vencido'
    # assinatura autorizada: espera a cobrança automática por até 3 dias
    assert ac.bloqueio(conta(plano_expira=vencido, mp_assinatura_status='authorized'), AGORA) is None
    assert ac.bloqueio(conta(plano_expira=AGORA - dt.timedelta(days=4), mp_assinatura_status='authorized'),
                       AGORA) == 'vencido'
    assert ac.bloqueio(conta(plano_expira=vencido, mp_assinatura_status='cancelled'), AGORA) == 'vencido'
    assert ac.bloqueio(conta(plano='starter', plano_expira=vencido), AGORA) is None
    assert ac.bloqueio(None, AGORA) is None


def test_pagamento_vindo_de_assinatura():
    pay = {'point_of_interaction': {'type': 'SUBSCRIPTIONS',
                                    'transaction_data': {'subscription_id': '2c9380847e9b451c017ea1bd70ba0219'}}}
    assert ac.subscription_id(pay) == '2c9380847e9b451c017ea1bd70ba0219'
    assert ac.subscription_id({'metadata': {'preapproval_id': 'abc12345'}}) == 'abc12345'
    assert ac.subscription_id({'metadata': None}) is None
    assert ac.subscription_id({'point_of_interaction': {'transaction_data': {'subscription_id': '1; drop'}}}) is None
    assert ac.valor_aceito(48.5, 48.5) and ac.valor_aceito(97, 48.5) and not ac.valor_aceito(48.0, 48.5)


# --- e-mails de quem tem a cobrança automática --------------------------------------

class BancoFunil:
    def __init__(self, usuarios):
        self.usuarios, self._r, self.updates = usuarios, None, []

    def cursor(self):
        return self

    def commit(self):
        pass

    def execute(self, sql, params=None):
        s = ' '.join(sql.split())
        self._r = None
        if s.startswith('SELECT NOW()'):
            self._r = [{'agora': AGORA}]
        elif s.startswith('SELECT id, email, empresa_nome, schema_name, plano_expira, criado_em'):
            self._r = [dict(u) for u in self.usuarios]
        elif s.startswith('UPDATE users SET'):
            self.updates.append((s, params))
            self._r = [{'id': 1}]

    def fetchone(self):
        return self._r[0] if self._r else None

    def fetchall(self):
        return self._r or []


def _no_teste(uid, expira, **k):
    u = {'id': uid, 'email': f'c{uid}@empresa.com.br', 'empresa_nome': f'Cliente {uid}', 'schema_name': f'emp_{uid}',
         'plano_expira': expira, 'criado_em': AGORA - dt.timedelta(days=12), 'funil_ultimo_email_em': None,
         'mp_assinatura_status': None, 'mp_assinatura_valor': None, 'mp_assinatura_inicio': None}
    u.update({c: False for c in ef.COLUNA.values()})
    u.update(k)
    return u


def test_quem_tem_cartao_recebe_o_aviso_da_cobranca_e_nao_o_assine(monkeypatch):
    monkeypatch.setattr(ef, 'migrar', lambda cur: None)
    monkeypatch.setattr(ef, 'resumo_leads', lambda cur, s: {'validos': 9, 'cnpj': 2, 'decisor': 0, 'contatados': 0})
    fim = AGORA + dt.timedelta(days=1, hours=20)
    banco = BancoFunil([
        _no_teste(1, fim),                                                     # sem cartão: "assine"
        _no_teste(2, fim, mp_assinatura_status='authorized', mp_assinatura_valor=48.5, mp_assinatura_inicio=fim),
        _no_teste(3, AGORA - dt.timedelta(hours=6), mp_assinatura_status='authorized'),   # acabou: nada
    ])
    enviados = []
    ef.rodar(banco, lambda para, assunto, html: enviados.append((para, assunto, html)) or True,
             'https://www.turbovenda.com.br', 97.0)
    por_conta = {p: (a, h) for p, a, h in enviados}
    assert 'c3@empresa.com.br' not in por_conta
    assunto, html = por_conta['c2@empresa.com.br']
    assert '1ª cobrança em' in assunto and 'R$ 48,50' in html and 'Depois, R$ 97 por mês' in html
    assert '/configurar#assinatura' in html and 'nada é cobrado' in html
    assert 'Assinar por' in por_conta['c1@empresa.com.br'][1]


def test_renovacao_a_mao_nao_vai_para_quem_tem_cobranca_automatica(monkeypatch):
    monkeypatch.setattr(ef, 'migrar', lambda cur: None)

    class Banco(BancoFunil):
        def execute(self, sql, params=None):
            s = ' '.join(sql.split())
            self._r = None
            if s.startswith('SELECT NOW()'):
                self._r = [{'agora': AGORA}]
            elif "FROM users WHERE plano IN ('starter', 'pro')" in s:
                self._r = [{'id': 5, 'email': 'c5@empresa.com.br', 'empresa_nome': 'C5', 'schema_name': 'emp_5',
                            'plano': 'starter', 'plano_expira': AGORA + dt.timedelta(days=2),
                            'renovacao_aviso_para': None, 'renovacao_vencido_para': None,
                            'mp_assinatura_status': 'authorized'}]
    enviados = []
    res = ef.rodar_pagantes(Banco([]), lambda *a: enviados.append(a) or True, 'https://x', {'starter': 97.0})
    assert res['renova'] == 0 and not enviados


# --- dentro do app -------------------------------------------------------------------

if os.environ.get('DATABASE_URL'):
    import app  # noqa: E402
else:
    app = None
precisa_app = pytest.mark.skipif(app is None, reason='precisa de DATABASE_URL (mesmo falsa) para importar o app')


@pytest.fixture
def ligado(monkeypatch):
    def ligar(pct, token='teste'):
        monkeypatch.setattr(app, 'MP_ACCESS_TOKEN', token)
        monkeypatch.setenv(ac.VARIAVEL_PCT, str(pct))
    return ligar


@precisa_app
def test_experimento_desligado_nao_sorteia_ninguem(monkeypatch, ligado):
    monkeypatch.delenv(ac.VARIAVEL_PCT, raising=False)
    monkeypatch.setattr(app, 'MP_ACCESS_TOKEN', 'teste')
    assert not app.experimento_ligado('teste_cartao')
    with app.app.test_request_context('/', headers={'Cookie': 'tv_vid=v1'}):
        assert app.variante('teste_cartao') is None
        assert not getattr(app.g, 'experimentos', None)
    ligado(100, token='')                       # sem Mercado Pago, nunca liga
    assert not app.experimento_ligado('teste_cartao')


@precisa_app
def test_experimento_ligado_estavel_e_respeita_recusa(ligado):
    ligado(50)
    vistas = set()
    for i in range(60):
        with app.app.test_request_context('/', headers={'Cookie': f'tv_vid=visitante{i}'}):
            v = app.variante('teste_cartao')
            assert app.variante('teste_cartao') == v and app.g.experimentos == {'teste_cartao': v}
            assert app.variante('teste_cartao', registrar=False) == v      # a mesma no cadastro
            vistas.add(v)
    assert vistas == {'sem', 'com'}
    with app.app.test_request_context('/', headers={'Cookie': 'tv_consent=rejected; tv_vid=x'}):
        assert app.variante('teste_cartao') == 'sem'
    with app.app.test_request_context('/'):
        assert app.variante('teste_cartao', registrar=False) is None
    ligado(100)
    with app.app.test_request_context('/', headers={'Cookie': 'tv_vid=qualquer'}):
        assert app.variante('teste_cartao') == 'com'


@precisa_app
def test_exposicao_so_com_o_experimento_ligado(monkeypatch, ligado):
    evs = []
    monkeypatch.setattr(app, '_evento', lambda nome, uid=None, **p: evs.append((nome, p)))
    chrome = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0 Safari/537.36'
    corpo = {'nome': 'experimento_exposto', 'props': {'exp': 'teste_cartao', 'variante': 'com'}, 'path': '/cadastro'}
    c = app.app.test_client()
    monkeypatch.delenv(ac.VARIAVEL_PCT, raising=False)
    c.post('/api/t/evento', json=corpo, headers={'User-Agent': chrome})
    assert not evs
    ligado(20)
    c.post('/api/t/evento', json=corpo, headers={'User-Agent': chrome})
    c.post('/api/t/evento', json=dict(corpo, props={'exp': 'pseo_cta', 'variante': 'a'}),   # acabou
           headers={'User-Agent': chrome})
    c.post('/api/t/evento', json=corpo, headers={'User-Agent': 'python-requests/2.32'})       # robô
    assert evs == [('experimento_exposto', {'exp': 'teste_cartao', 'variante': 'com', 'path': '/cadastro', 'js': 1})]


@precisa_app
def test_cadastro_mostra_a_regra_da_cobranca_so_na_versao_com(ligado):
    c = app.app.test_client()
    html = c.get('/cadastro').get_data(as_text=True)
    assert 'class="aviso-cartao"' not in html and "exp:'teste_cartao'" not in html
    ligado(100)
    c.set_cookie('tv_vid', 'v1')
    html = c.get('/cadastro').get_data(as_text=True)
    assert 'A 1ª cobrança, de R$ 48,50' in html and 'nada é cobrado' in html
    assert 'sem cartão' not in html.lower()                       # nada de prometer o contrário
    assert "exp:'teste_cartao',variante:\"com\"" in html


class BancoMP:
    """Conexão falsa para _mp_aplicar e a sincronização da assinatura."""
    def __init__(self, contas):
        self.contas, self.aplicados, self.log, self._r = contas, set(), [], None

    def __call__(self, *a, **k):
        return self

    def cursor(self):
        return self

    def execute(self, sql, params=None):
        s = ' '.join(sql.split())
        self.log.append((s, params))
        self._r = None
        if 'WHERE mp_assinatura_id = %s' in s and s.startswith('SELECT'):
            self._r = next((dict(c) for c in self.contas if c['mp_assinatura_id'] == params[0]), None)
        elif 'SET aplicado_em' in s and params[0] not in self.aplicados:
            self.aplicados.add(params[0])
            self._r = {'id': 1}

    def fetchone(self):
        return self._r

    def commit(self):
        pass

    def close(self):
        pass

    def planos(self):
        return [p for s, p in self.log if s.startswith('UPDATE users SET plano')]


SID = '2c9380847e9b451c017ea1bd70ba0219'


def _cobranca(valor=48.5, sid=SID, ref='user_7_starter', pid=900):
    return {'id': pid, 'status': 'approved', 'transaction_amount': valor, 'external_reference': ref,
            'payment_method_id': 'master',
            'point_of_interaction': {'type': 'SUBSCRIPTIONS', 'transaction_data': {'subscription_id': sid}}}


@precisa_app
def test_cobranca_da_assinatura_libera_o_plano_pelo_valor_combinado(monkeypatch):
    banco = BancoMP([{'id': 7, 'mp_assinatura_id': SID, 'mp_assinatura_valor': 48.5}])
    monkeypatch.setattr(app, '_conn', banco)
    cheio = []
    monkeypatch.setattr(app, '_mp_assinatura_preco_cheio', lambda uid, sid, plano: cheio.append((uid, sid, plano)))
    monkeypatch.setattr(app.threading, 'Thread', lambda target, args, daemon: type('T', (), {'start': lambda s: target(*args)})())
    assert app._mp_aplicar(_cobranca()) == ('approved', 'starter')
    assert banco.planos() == [('starter', 7)]
    assert cheio == [(7, SID, 'starter')]                     # as próximas saem pelo preço cheio
    # a mesma metade sem assinatura (sem a marca da oferta) não libera nada
    banco2 = BancoMP([])
    monkeypatch.setattr(app, '_conn', banco2)
    assert app._mp_aplicar(_cobranca(sid=None, pid=901) | {'point_of_interaction': {}}) == ('approved', 'starter')
    assert banco2.planos() == []
    # assinatura de uma conta, referência de outra: não libera
    banco3 = BancoMP([{'id': 7, 'mp_assinatura_id': SID, 'mp_assinatura_valor': 48.5}])
    monkeypatch.setattr(app, '_conn', banco3)
    assert app._mp_aplicar(_cobranca(ref='user_8_starter', pid=902)) == ('approved', 'starter')
    assert banco3.planos() == []


@precisa_app
def test_webhook_da_assinatura_le_tudo_no_mercado_pago(monkeypatch):
    monkeypatch.setattr(app, 'MP_ACCESS_TOKEN', 'teste')
    monkeypatch.delenv('MP_WEBHOOK_SECRET', raising=False)
    lidos, sincronizados, aplicados = [], [], []

    def http(metodo, caminho, corpo=None):
        lidos.append((metodo, caminho))
        if caminho.startswith('/authorized_payments/'):
            return {'id': 55, 'preapproval_id': SID, 'payment': {'id': 900, 'status': 'approved'}}
        return {'id': SID, 'status': 'authorized', 'external_reference': 'user_7_starter'}
    monkeypatch.setattr(app, '_mp_assinatura_http', http)
    monkeypatch.setattr(app, '_mp_assinatura_sincronizar', lambda pre, uid=None: sincronizados.append(pre['id']))
    monkeypatch.setattr(app, '_mp_consultar', lambda pid: _cobranca(pid=int(pid)))
    monkeypatch.setattr(app, '_mp_aplicar', lambda pay, uid=None, assinatura_id=None: aplicados.append(
        (pay['id'], assinatura_id)) or ('approved', 'starter'))
    c = app.app.test_client()
    assert c.post('/webhook/mercadopago', json={'type': 'subscription_preapproval', 'data': {'id': SID}}).status_code == 200
    assert c.post('/webhook/mercadopago', json={'type': 'subscription_authorized_payment',
                                                'data': {'id': '55'}}).status_code == 200
    c.post('/webhook/mercadopago', json={'type': 'subscription_preapproval', 'data': {'id': '../x'}})   # id inválido
    assert sincronizados == [SID] and aplicados == [(900, SID)]
    assert lidos == [('GET', f'/preapproval/{SID}'), ('GET', '/authorized_payments/55')]


@precisa_app
def test_sincronizar_so_reconhece_a_assinatura_da_propria_conta(monkeypatch):
    evs = []
    monkeypatch.setattr(app, '_evento', lambda nome, uid=None, **p: evs.append((nome, uid)))
    conta = {'id': 7, 'mp_assinatura_id': SID, 'mp_assinatura_status': 'pending',
             'mp_assinatura_autorizada_em': None, 'mp_assinatura_valor': 48.5}
    banco = BancoMP([conta])
    monkeypatch.setattr(app, '_conn', banco)
    pre = {'id': SID, 'status': 'authorized', 'external_reference': 'user_7_starter'}
    assert app._mp_assinatura_sincronizar(pre) == 'authorized'
    assert evs == [('assinatura_autorizada', 7)]
    assert app._mp_assinatura_sincronizar(dict(pre, external_reference='user_8_starter')) is None
    assert app._mp_assinatura_sincronizar(dict(pre, id='outra12345')) is None
    assert app._mp_assinatura_sincronizar(dict(pre, status='qualquer')) is None
    assert app._mp_assinatura_sincronizar(pre, uid_esperado=9) is None


@precisa_app
def test_cancelar_no_app_e_devolucao_cancela_antes(monkeypatch):
    monkeypatch.setattr(app, '_sessao_valida', lambda uid, v: True)
    monkeypatch.setattr(app, 'MP_ACCESS_TOKEN', 'teste')
    c = app.app.test_client()
    assert c.post('/api/assinatura/cancelar', json={}).status_code in (302, 401)      # exige login
    with c.session_transaction() as s:
        s['user_id'] = 7
    conta = {'id': 7, 'plano': 'trial', 'mp_assinatura_id': SID, 'mp_assinatura_status': 'authorized'}
    monkeypatch.setattr(app, 'get_current_user', lambda: dict(conta))
    banco = BancoMP([])
    monkeypatch.setattr(app, '_conn', banco)
    evs = []
    monkeypatch.setattr(app, '_evento', lambda nome, uid=None, **p: evs.append((nome, p)))
    pedidos = []
    monkeypatch.setattr(app, '_mp_assinatura_http', lambda m, cam, corpo=None: pedidos.append((m, cam, corpo)) or {'id': SID})
    assert c.post('/api/assinatura/cancelar', json={}).get_json() == {'ok': True}
    assert pedidos == [('PUT', f'/preapproval/{SID}', {'status': 'cancelled'})]
    assert evs == [('assinatura_cancelada', {'por': 'cliente', 'fase': 'teste'})]
    assert any("SET mp_assinatura_status = 'cancelled'" in s for s, _ in banco.log)
    # devolução: se o MP não cancelar a assinatura, não devolve (senão viria a cobrança do mês seguinte)
    monkeypatch.setattr(app, '_garantia_da_conta', lambda uid: {'mp_payment_id': '900', 'valor': 48.5})
    monkeypatch.setattr(app, '_mp_assinatura_http', lambda m, cam, corpo=None: None)
    devolvidos = []
    monkeypatch.setattr(app, '_mp_devolver', lambda pid: devolvidos.append(pid) or True)
    assert c.post('/api/garantia/devolver', json={}).status_code == 502 and not devolvidos


@precisa_app
def test_init_point_so_do_mercado_pago():
    assert app._pagina_do_mp('https://www.mercadopago.com.br/subscriptions/checkout?preapproval_id=x')
    assert app._pagina_do_mp('https://sandbox.mercadopago.com.br/subscriptions/checkout?x=1')
    assert not app._pagina_do_mp('http://www.mercadopago.com.br/x')
    assert not app._pagina_do_mp('https://mercadopago.com.br.golpe.com/x')
    assert not app._pagina_do_mp(None)


@precisa_app
def test_tela_do_cartao_e_rotas_exigem_a_versao_com(monkeypatch):
    monkeypatch.setattr(app, '_sessao_valida', lambda uid, v: True)
    monkeypatch.setattr(app, '_bloqueio_painel', lambda uid: None)
    c = app.app.test_client()
    with c.session_transaction() as s:
        s['user_id'] = 7
    fim = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) + dt.timedelta(days=14)
    conta = {'id': 7, 'email': 'c7@empresa.com.br', 'plano': 'trial', 'plano_expira': fim, 'teste_cartao': 'sem'}
    monkeypatch.setattr(app, 'get_current_user', lambda: dict(conta))
    monkeypatch.setattr(app, '_ja_pagou', lambda uid: False)
    assert c.get('/teste/cartao').status_code == 302                         # versão "sem": vai ao painel
    assert c.post('/api/teste/cartao', json={}).status_code == 400
    conta['teste_cartao'] = 'com'
    evs = []
    monkeypatch.setattr(app, '_evento', lambda nome, uid=None, **p: evs.append((nome, p)))
    html = c.get('/teste/cartao').get_data(as_text=True)
    assert 'Cadastrar o cartão no Mercado Pago' in html and 'R$ 48,50' in html and 'R$ 97 por mês' in html
    assert fim.strftime('%d/%m') in html or (fim - dt.timedelta(hours=3)).strftime('%d/%m') in html
    assert ('paywall_viewed', {'origem': 'teste_cartao', 'plano': 'starter'}) in evs
    # cria a assinatura com a 1ª cobrança no fim do teste e devolve a página do MP
    monkeypatch.setattr(app, 'MP_ACCESS_TOKEN', 'teste')
    pedidos = []
    monkeypatch.setattr(app, '_mp_assinatura_http', lambda m, cam, corpo=None: pedidos.append((m, cam, corpo)) or {
        'id': SID, 'status': 'pending', 'init_point': 'https://www.mercadopago.com.br/subscriptions/checkout?x=1'})
    banco = BancoMP([])
    monkeypatch.setattr(app, '_conn', banco)
    d = c.post('/api/teste/cartao', json={}).get_json()
    assert d == {'ok': True, 'init_point': 'https://www.mercadopago.com.br/subscriptions/checkout?x=1'}
    metodo, caminho, corpo = pedidos[0]
    assert (metodo, caminho) == ('POST', '/preapproval') and corpo['external_reference'] == 'user_7_starter'
    assert corpo['auto_recurring']['transaction_amount'] == 48.5
    assert corpo['auto_recurring']['start_date'].startswith(fim.strftime('%Y-%m-%d'))
    assert any(s.startswith('UPDATE users SET mp_assinatura_id') for s, _ in banco.log)


@precisa_app
def test_volta_do_mercado_pago_segue_o_cadastro(monkeypatch):
    monkeypatch.setattr(app, '_sessao_valida', lambda uid, v: True)
    monkeypatch.setattr(app, '_bloqueio_painel', lambda uid: None)
    monkeypatch.setattr(app, 'MP_ACCESS_TOKEN', 'teste')
    monkeypatch.setattr(app, 'get_current_user', lambda: {'id': 7, 'plano': 'trial', 'teste_cartao': 'com',
                                                          'mp_assinatura_id': SID})
    monkeypatch.setattr(app, '_mp_assinatura_http', lambda m, cam, corpo=None: {'id': SID})
    estado = {'status': 'pending'}
    monkeypatch.setattr(app, '_mp_assinatura_sincronizar', lambda pre, uid=None: estado['status'])
    c = app.app.test_client()
    with c.session_transaction() as s:
        s['user_id'] = 7
        s['just_registered'] = True
    r = c.get(f'/teste/cartao/volta?preapproval_id={SID}')
    assert r.status_code == 302 and '/teste/cartao?voltou=1' in r.headers['Location']   # ainda não autorizou
    estado['status'] = 'authorized'
    r = c.get(f'/teste/cartao/volta?preapproval_id={SID}')
    assert r.headers['Location'].endswith('/configurar')                               # cadastro sem alvo
    with c.session_transaction() as s:
        s['primeira_entrega'] = {'n': 20, 'segmento': 'X', 'municipio': 'Y', 'uf': 'RS'}
    r = c.get(f'/teste/cartao/volta?preapproval_id={SID}')
    assert r.headers['Location'].endswith('/dashboard')                                # veio da página com os 20
