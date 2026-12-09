# -*- coding: utf-8 -*-
"""Oferta do 1º mês, link de pagamento em 1 clique, garantia, indicação e a
reativação de testes vencidos (prompt "só ação", 01/12/2026)."""
import os
import re
import sys
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import emails_funil as ef  # noqa: E402
import oferta  # noqa: E402

AGORA = datetime(2026, 12, 1, 12, 0)
R = {'validos': 37, 'cnpj': 20, 'decisor': 6, 'contatados': 0}


# ------------------------------------------------------------- regras puras ---

def test_preco_do_primeiro_mes_e_o_minimo_aceito():
    assert oferta.preco(97, True) == 48.5 and oferta.preco(297, True) == 148.5
    assert oferta.preco(97, False) == 97.0
    assert oferta.reais(48.5) == 'R$ 48,50' and oferta.reais(97) == 'R$ 97'
    com = {'oferta': oferta.CODIGO_OFERTA}
    assert oferta.valor_minimo(97, com, ja_pagou_antes=False) == pytest.approx(48.49)
    assert oferta.valor_minimo(97, com, ja_pagou_antes=True) == pytest.approx(96.99)   # renovação paga cheio
    assert oferta.valor_minimo(97, {}, ja_pagou_antes=False) == pytest.approx(96.99)   # sem a marca, preço cheio


def test_token_do_link_de_pagamento():
    t = oferta.token_pagar('segredo', 42)
    assert oferta.uid_do_token('segredo', t) == 42
    assert oferta.uid_do_token('outro', t) is None
    assert oferta.uid_do_token('segredo', '43.' + t.split('.')[1]) is None
    for ruim in (None, '', '42', 'x.y', '٤٢.abc', '42.' + 'a' * 24):
        assert oferta.uid_do_token('segredo', ruim) is None


def test_link_de_pagamento_vence_em_7_dias():
    agora = 1_800_000_000
    t = oferta.token_pagar('segredo', 42, agora=agora)
    assert oferta.uid_do_token('segredo', t, agora=agora + 6 * 86400) == 42
    assert oferta.uid_do_token('segredo', t, agora=agora + 7 * 86400 + 1) is None
    uid, vence, assinatura = t.split('.')
    # trocar o prazo invalida a assinatura (não dá para esticar o link)
    assert oferta.uid_do_token('segredo', f'{uid}.{int(vence) + 86400}.{assinatura}', agora=agora) is None
    # formato antigo, sem prazo (<id>.<hmac>): não abre mais o pagamento
    assert oferta.uid_do_token('segredo', f'{uid}.{assinatura}', agora=agora) is None


def test_link_vencido_leva_ao_login_e_a_tela_de_planos(monkeypatch):
    monkeypatch.setattr(app, '_usuario_por_id', lambda uid: _usuario() if uid == 7 else None)
    c = app.app.test_client()
    velho = oferta.token_pagar(app.app.secret_key, 7, agora=1_000_000_000)
    r = c.get(f'/pagar/{velho}?plano=pro&origem=email_acabou')
    assert r.status_code == 302 and r.headers['Location'].endswith('/assinar?plano=pro&origem=email_acabou')


def test_garantia_so_na_primeira_compra_e_por_7_dias():
    pag = {'status': 'approved', 'aplicado_em': AGORA - timedelta(days=6)}
    assert oferta.pode_devolver(pag, AGORA, 1)
    assert not oferta.pode_devolver(pag, AGORA, 2)                                   # já renovou
    assert not oferta.pode_devolver(dict(pag, aplicado_em=AGORA - timedelta(days=8)), AGORA, 1)
    assert not oferta.pode_devolver(dict(pag, status='refunded'), AGORA, 1)
    assert not oferta.pode_devolver(None, AGORA, 0)


# ----------------------------------------------------------------- e-mails ---

def test_nenhum_email_pede_resposta_e_os_de_venda_levam_ao_pagamento():
    url = 'https://www.turbovenda.com.br/pagar/7.abc?plano=starter'
    for etapa, fn in ef.MODELOS.items():
        _, html = fn('ACME', R, AGORA + timedelta(days=2), 'https://x', 97, url_pagar=url)
        assert 'responda' not in html.lower(), etapa
    for etapa in ('cota', '2dias', 'acabou'):
        assunto, html = ef.MODELOS[etapa]('ACME', R, AGORA, 'https://x', 97, url_pagar=url)
        assert url in html and 'R$ 48,50' in html and 'garantia' in html.lower(), etapa
    for fn in (ef.email_renova, ef.email_pix_pendente):
        _, html = fn('ACME', 'starter', 97.0, AGORA, 'https://x', url_pagar=url) if fn is ef.email_renova \
            else fn('ACME', 'starter', 97.0, 'https://x', url_pagar=url)
        assert url in html


def test_etapas_da_reativacao():
    u = {'plano_expira': AGORA - timedelta(days=6), 'reativa1_em': None, 'reativa2_em': None}
    assert ef._etapa_reativa(u, AGORA) == 'reativa1'
    assert ef._etapa_reativa(dict(u, plano_expira=AGORA - timedelta(days=2)), AGORA) is None
    assert ef._etapa_reativa(dict(u, plano_expira=AGORA - timedelta(days=90)), AGORA) is None
    feito = dict(u, plano_expira=AGORA - timedelta(days=25), reativa1_em=AGORA - timedelta(days=16))
    assert ef._etapa_reativa(feito, AGORA) == 'reativa2'
    assert ef._etapa_reativa(dict(feito, reativa1_em=AGORA - timedelta(days=3)), AGORA) is None
    assert ef._etapa_reativa(dict(feito, reativa2_em=AGORA), AGORA) is None
    assunto, html = ef.email_reativa('ACME', R, AGORA - timedelta(days=6), 'https://x', 97, url_pagar='https://p')
    assert '37' in assunto and 'R$ 48,50' in html and 'https://p' in html and 'responda' not in html.lower()


class BancoReativa:
    """Responde às consultas de rodar_reativacao."""
    def __init__(self, usuarios):
        self.usuarios, self._r, self.marcados = usuarios, None, []

    def cursor(self):
        return self

    def commit(self):
        pass

    def execute(self, sql, params=None):
        s = ' '.join(sql.split())
        self._r = []
        if s.startswith('SELECT NOW()'):
            self._r = [{'agora': AGORA}]
        elif s.startswith('SELECT id, email, empresa_nome, schema_name, plano_expira, funil_ultimo_email_em, reativa'):
            self._r = [dict(u) for u in self.usuarios]
        elif s.startswith('SELECT to_regclass'):
            self._r = [{'t': 'ok'}]
        elif s.startswith('SELECT COUNT(*) AS validos'):
            self._r = [{'validos': 12, 'cnpj': 4, 'decisor': 1, 'contatados': 0}]
        elif s.startswith('UPDATE users SET reativa1_em') or s.startswith('UPDATE users SET reativa2_em'):
            if 'IS NULL RETURNING' in s:
                self.marcados.append(params[2])
                self._r = [{'id': params[2]}]

    def fetchone(self):
        return self._r[0] if self._r else None

    def fetchall(self):
        return self._r or []


def test_reativacao_envia_uma_vez_com_link_e_descadastro():
    usuarios = [{'id': i, 'email': f'c{i}@empresa.com.br', 'empresa_nome': f'C{i}', 'schema_name': f'emp_{i}',
                 'plano_expira': AGORA - timedelta(days=7), 'funil_ultimo_email_em': None,
                 'reativa1_em': None, 'reativa2_em': None} for i in (1, 2)]
    usuarios[1]['funil_ultimo_email_em'] = AGORA - timedelta(hours=2)   # recebeu outro e-mail hoje
    banco, enviados = BancoReativa(usuarios), []
    res = ef.rodar_reativacao(banco, lambda para, a, h: enviados.append((para, h)) or True, 'https://x', 97,
                              descadastro=lambda uid: f'https://x/descadastrar/{uid}.a',
                              link_pagar=lambda uid, etapa: f'https://x/pagar/{uid}.t?origem=email_{etapa}')
    assert res['reativa1'] == 1 and banco.marcados == [1]
    para, html = enviados[0]
    assert para == 'c1@empresa.com.br' and '/pagar/1.t' in html and '/descadastrar/1.a' in html


# ------------------------------------------------------------------- app ---

if not os.environ.get('DATABASE_URL'):
    pytest.skip('precisa de DATABASE_URL (mesmo falsa) para importar o app', allow_module_level=True)

import app  # noqa: E402
import painel_crescimento  # noqa: E402


class BancoPag:
    """Conexão falsa para _mp_aplicar: `anterior` diz se já houve plano liberado."""
    def __init__(self, anterior=False):
        self.anterior, self.aplicados, self.log, self._ret = anterior, set(), [], None

    def __call__(self, *a, **k):
        return self

    def cursor(self):
        return self

    def execute(self, sql, params=None):
        s = ' '.join(sql.split())
        self.log.append((s, params))
        self._ret = None
        if s.startswith('SELECT 1 AS x FROM pagamentos'):
            self._ret = {'x': 1} if self.anterior else None
        elif 'SET aplicado_em' in s and params[0] not in self.aplicados:
            self.aplicados.add(params[0])
            self._ret = {'id': 1}

    def fetchone(self):
        return self._ret

    def commit(self):
        pass

    def close(self):
        pass

    def liberados(self):
        return [p for s, p in self.log if s.startswith('UPDATE users SET plano')]


def _pay(valor, pid, meta_extra=None):
    meta = {'user_id': 7, 'plano': 'starter'}
    meta.update(meta_extra or {})
    return {'id': pid, 'status': 'approved', 'transaction_amount': valor, 'metadata': meta}


def test_metade_do_preco_libera_so_na_primeira_compra_com_a_oferta(monkeypatch):
    banco = BancoPag()
    monkeypatch.setattr(app, '_conn', banco)
    assert app._mp_aplicar(_pay(48.5, 1, {'oferta': oferta.CODIGO_OFERTA})) == ('approved', 'starter')
    assert len(banco.liberados()) == 1
    banco2 = BancoPag()
    monkeypatch.setattr(app, '_conn', banco2)
    app._mp_aplicar(_pay(48.5, 2))                                        # sem a marca da oferta
    assert banco2.liberados() == []
    banco3 = BancoPag(anterior=True)
    monkeypatch.setattr(app, '_conn', banco3)
    app._mp_aplicar(_pay(48.5, 3, {'oferta': oferta.CODIGO_OFERTA}))       # já pagou antes: preço cheio
    assert banco3.liberados() == []


def test_metadata_marca_a_oferta_so_na_primeira():
    assert app._mp_metadata(7, 'starter', True)['oferta'] == oferta.CODIGO_OFERTA
    assert 'oferta' not in app._mp_metadata(7, 'starter', False)


def _usuario(**k):
    u = {'id': 7, 'email': 'c7@empresa.com.br', 'empresa_nome': 'ACME', 'schema_name': 'emp_7',
         'plano': 'trial', 'plano_expira': datetime.now() - timedelta(days=2), 'ativo': True}
    u.update(k)
    return u


def test_link_de_pagamento_sem_login(monkeypatch):
    monkeypatch.setattr(app, '_usuario_por_id', lambda uid: _usuario() if uid == 7 else None)
    monkeypatch.setattr(app, '_ja_pagou', lambda uid: False)
    c = app.app.test_client()
    assert c.get('/pagar/7.nao-assinado').status_code == 302
    token = oferta.token_pagar(app.app.secret_key, 7)
    r = c.get(f'/pagar/{token}?plano=starter&origem=email_acabou')
    html = r.get_data(as_text=True)
    assert r.status_code == 200 and 'noindex' in r.headers.get('X-Robots-Tag', '')
    assert 'Pagar R$ 48,50 com Pix' in html and 'Garantia de 7 dias' in html
    assert 'c7@empresa.com.br' not in html and 'wa.me' not in html     # sem dado pessoal e sem "fale comigo"
    monkeypatch.setattr(app, '_ja_pagou', lambda uid: True)
    html = c.get(f'/pagar/{token}?plano=pro').get_data(as_text=True)
    assert 'Pagar R$ 297 com Pix' in html and '48,50' not in html


def test_api_do_link_recusa_token_ruim(monkeypatch):
    monkeypatch.setattr(app, 'MP_ACCESS_TOKEN', 'teste')
    monkeypatch.setattr(app, '_usuario_por_id', lambda uid: None)
    c = app.app.test_client()
    assert c.post('/api/pagar/7.xyz/pix', json={'plano': 'starter'}).status_code == 404
    assert c.post('/api/pagar/7.xyz/cartao', json={'plano': 'starter'}).status_code == 404


def test_assinar_leva_ao_link_da_propria_conta():
    c = app.app.test_client()
    r = c.get('/assinar?plano=pro&origem=faixa_cota')
    assert r.status_code == 302 and '/login' in r.headers['Location']
    with c.session_transaction() as s:
        s['user_id'] = 7
    r = c.get('/assinar?plano=pro&origem=faixa_cota')
    destino = r.headers['Location']
    assert destino.endswith('?plano=pro&origem=faixa_cota') and '/pagar/' in destino
    token = destino.split('/pagar/', 1)[1].split('?', 1)[0]
    assert oferta.uid_do_token(app.app.secret_key, token) == 7


def test_devolucao_e_avaliacao_exigem_login():
    c = app.app.test_client()
    assert c.post('/api/garantia/devolver', json={}).status_code in (302, 401)
    assert c.get('/avaliar').status_code in (302, 401)


def test_precos_mostram_a_oferta_que_o_servidor_cobra(monkeypatch):
    monkeypatch.setattr(app, '_avaliacoes_publicas', lambda limite=6: [])
    html = app.app.test_client().get('/precos').get_data(as_text=True)
    for plano in ('starter', 'pro'):
        assert oferta.reais(oferta.preco(app.MP_PLANOS[plano]['valor'], True)) in html
    assert 'Garantia de 7 dias' in html and 'id="perguntas"' in html and 'mailto:' not in html


def test_avaliacoes_publicas_so_aparecem_com_texto_real(monkeypatch):
    monkeypatch.setattr(app, '_avaliacoes_publicas', lambda limite=6: [
        {'nota': 5, 'texto': 'Achei os fornecedores certos em uma semana.', 'mes': 'desde nov/2026'}])
    html = app.app.test_client().get('/precos').get_data(as_text=True)
    assert 'Achei os fornecedores certos' in html and 'O que dizem os clientes' in html


def test_tarefas_do_dono_curtas():
    t = painel_crescimento.TAREFAS_DONO
    assert 1 <= len(t) <= 3
    assert all(x['minutos'] < 10 and x['passos'] for x in t)


def test_nenhuma_tela_nova_manda_falar_no_whatsapp():
    for nome in ('pagar.html', 'avaliar.html'):
        html = open(os.path.join(os.path.dirname(__file__), '..', 'templates', nome), encoding='utf-8').read()
        assert not re.search(r'wa\.me|mailto:|fale conosco|fale comigo', html, re.I), nome
