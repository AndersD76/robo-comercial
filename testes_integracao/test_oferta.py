# -*- coding: utf-8 -*-
"""Oferta, link de pagamento, garantia, indicação, reativação e avaliação
contra o PostgreSQL de verdade (o SQL novo de 01/12/2026)."""
import emails_funil as ef
import oferta
from conftest import A, cliente_logado, sql


def _lead(schema, nome='Metalúrgica Alfa'):
    sql(f"INSERT INTO {schema}.empresas (razao_social, cidade, estado, telefone) VALUES (%s, 'Erechim', 'RS', '54999990000')",
        (nome,))


def test_primeira_compra_pela_metade_e_garantia(monkeypatch):
    c, uid, schema, _ = cliente_logado()
    assert A._ja_pagou(uid) is False
    assert A._preco_para(uid, 'starter') == (48.5, True)
    pay = {'id': 910001, 'status': 'approved', 'transaction_amount': 48.5,
           'metadata': {'user_id': uid, 'plano': 'starter', 'oferta': oferta.CODIGO_OFERTA}}
    assert A._mp_aplicar(pay) == ('approved', 'starter')
    assert A._ja_pagou(uid) is True and A._preco_para(uid, 'starter') == (97.0, False)
    assert A._garantia_da_conta(uid)['mp_payment_id'] == '910001'
    monkeypatch.setattr(A, 'MP_ACCESS_TOKEN', 'teste')
    monkeypatch.setattr(A, '_mp_devolver', lambda pid: True)
    r = c.post('/api/garantia/devolver', json={})
    assert r.status_code == 200, r.get_data(as_text=True)
    u = sql('SELECT plano, trial_email_expired_sent FROM users WHERE id = %s', (uid,))[0]
    assert u['plano'] == 'trial' and u['trial_email_expired_sent'] is True
    assert sql("SELECT status FROM pagamentos WHERE mp_payment_id = '910001'")[0]['status'] == 'refunded'
    assert c.post('/api/garantia/devolver', json={}).status_code == 400     # só uma vez


def test_indicacao_premia_depois_da_garantia():
    _, quem, _, _ = cliente_logado()
    _, indicado, _, _ = cliente_logado()
    sql('UPDATE users SET indicado_por = %s WHERE id = %s', (quem, indicado))
    sql("""INSERT INTO pagamentos (user_id, mp_payment_id, status, valor, plano, aplicado_em)
           VALUES (%s, '910002', 'approved', 48.5, 'starter', NOW() - INTERVAL '2 days')""", (indicado,))
    assert A._premiar_indicacoes() == 0                                     # ainda na garantia
    sql("UPDATE pagamentos SET aplicado_em = NOW() - INTERVAL '8 days' WHERE mp_payment_id = '910002'")
    antes = sql('SELECT plano_expira FROM users WHERE id = %s', (quem,))[0]['plano_expira']
    assert A._premiar_indicacoes() == 1
    u = sql('SELECT plano, plano_expira FROM users WHERE id = %s', (quem,))[0]
    assert u['plano'] == 'starter' and (u['plano_expira'] - antes).days >= 29
    assert A._premiar_indicacoes() == 0                                     # uma vez por indicado


def test_reativacao_de_teste_vencido_com_leads(emails):
    _, uid, schema, email = cliente_logado()
    _lead(schema)
    sql("UPDATE users SET plano_expira = NOW() - INTERVAL '6 days' WHERE id = %s", (uid,))
    conn = A._conn()
    try:
        res = ef.rodar_reativacao(conn, A._send_system_email, A.APP_URL, 97.0,
                                  descadastro=A._link_descadastro, link_pagar=A._link_pagar_email)
    finally:
        conn.close()
    assert res['reativa1'] >= 1
    meus = [e for e in emails if e[0] == email]
    assert len(meus) == 1 and f'/pagar/{oferta.token_pagar(A.app.secret_key, uid)}' in meus[0][2]


def test_tela_de_teste_vencido_mostra_leads_e_paga_em_1_clique():
    c, uid, schema, _ = cliente_logado()
    _lead(schema, 'Usinagem Beta')
    sql("UPDATE users SET plano_expira = NOW() - INTERVAL '1 day' WHERE id = %s", (uid,))
    r = c.get('/dashboard')
    assert r.status_code == 302 and '/trial-expirado' in r.headers['Location']
    html = c.get('/trial-expirado').get_data(as_text=True)
    assert 'Usinagem Beta' in html and 'Pagar R$ 48,50 com Pix' in html and '54999990000' not in html


def test_avaliacao_no_app_e_publicacao_so_com_autorizacao():
    c, uid, _, _ = cliente_logado()
    with c.session_transaction() as s:
        s['_csrf'] = 'csrf-teste'
    r = c.post('/avaliar', data={'_csrf': 'csrf-teste', 'nota': '5',
                                 'texto': 'Achei os compradores certos em poucos dias.', 'autoriza': ''})
    assert r.status_code == 200 and 'Obrigado' in r.get_data(as_text=True)
    assert not any('compradores certos' in a['texto'] for a in A._avaliacoes_publicas())
    c.post('/avaliar', data={'_csrf': 'csrf-teste', 'nota': '5',
                             'texto': 'Achei os compradores certos em poucos dias.', 'autoriza': '1'})
    assert any('compradores certos' in a['texto'] for a in A._avaliacoes_publicas())
