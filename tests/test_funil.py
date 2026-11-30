# -*- coding: utf-8 -*-
"""Funil de assinaturas (prompt v2): estatística, gargalo, meta, canais,
estágios, ativação e canal direto. Sem banco."""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import ativacao  # noqa: E402
import canal_direto as cd  # noqa: E402
import emails_funil as ef  # noqa: E402
import funil  # noqa: E402
import mapa_buscas  # noqa: E402


def test_wilson_zero_em_setenta_ainda_tem_teto():
    p, lo, hi = funil.wilson(0, 70)
    assert p == 0 and lo == 0 and 0.04 < hi < 0.06        # 0 de 70: até ~5%, abaixo da referência de 15%
    t = funil.taxa(3, 40)
    assert t['insuficiente'] and t['min'] < t['p'] < t['max']
    assert not funil.taxa(10, 100)['insuficiente']
    assert funil.taxa(0, 0)['p'] is None


def _m(qual, cad, aha, pag, ativ=None):
    x = {'qualificados': qual, 'qualificados_estimados': False, 'cadastros': cad, 'aha': aha,
         'ativados': ativ if ativ is not None else aha, 'checkout': 0, 'pagantes': pag,
         'taxa_cadastro': funil.taxa(cad, qual), 'taxa_aha': funil.taxa(aha, cad),
         'taxa_ativacao': funil.taxa(ativ if ativ is not None else aha, cad), 'taxa_pago': funil.taxa(pag, cad)}
    return {'total': x}


def test_gargalo_classificado_pelos_numeros():
    assert funil.gargalo(_m(2000, 10, 5, 1))[0] == 'landing/público'          # 0,5% de cadastro com amostra
    g, motivo, insuf = funil.gargalo(_m(673, 70, 48, 0))
    assert g == 'oferta/preço' and insuf                                      # 0/70: abaixo, mas amostra < 100
    assert funil.gargalo(_m(673, 70, 10, 0))[0] == 'onboarding/ativação'     # quase ninguém chega ao 1º valor
    assert funil.gargalo(_m(300, 12, 8, 3))[0] == 'distribuição'


def test_meta_usa_referencia_sem_amostra_e_marca_estimativa():
    # cadastro tem amostra (494 qualificados): usa a taxa real; teste → pago
    # (0 de 35) não tem: usa o ponto médio da referência e marca estimativa
    meta = funil.meta_do_mes(_m(494, 35, 24, 0), 10)
    assert meta['estimativa'] and round(meta['taxa_cadastro'], 4) == round(35 / 494, 4) and meta['taxa_pago'] == 0.20
    assert meta['necessarios_mes'] == 706 and meta['faltam_mes'] == 706 - 494
    sem_amostra = funil.meta_do_mes(_m(60, 3, 2, 0), 10)
    assert sem_amostra['taxa_cadastro'] == 0.035 and sem_amostra['necessarios_mes'] == 1429


def test_regras_nunca_param_o_trafego():
    m = _m(1200, 80, 50, 0)
    assert funil.regras(m, m)[0][0] == 'foco_conversao'                      # esforço extra na conversão
    assert not any(a[0] == 'parar_conteudo' for a in funil.regras(m, m))     # a produção segue
    m['total']['qualificados_estimados'] = True                               # estimativa não decide nada
    assert not any(a[0] == 'foco_conversao' for a in funil.regras(m, m))
    abaixo = {'abaixo': True, 'real': 497, 'meta': 560, 'marco': 30}
    assert ('acelerar' in [a[0] for a in funil.regras(m, m, abaixo)])
    assert 'acelerar' not in [a[0] for a in funil.regras(m, m, dict(abaixo, abaixo=False))]


def test_meta_de_trafego_em_rampa_por_canal():
    base = {'busca': 357, 'referencia': 138, 'social': 2, 'ia': 55}
    linhas = funil.meta_trafego(base, 710, estimativa=True)
    total = {mc: sum(x['meta'] for x in linhas if x['marco'] == mc) for mc in funil.MARCOS}
    assert sum(base.values()) < total[30] < total[60] < total[90] and total[90] >= 710
    por = {(x['marco'], x['canal']): x['meta'] for x in linhas}
    assert por[(90, 'outbound')] > por[(30, 'outbound')] > 0                  # canal novo ganha meta própria
    assert all(x['meta'] >= x['base'] for x in linhas) and all(x['estimativa'] for x in linhas)
    parado = funil.meta_trafego(base, 300)                                     # base já cobre: manter
    assert all(x['meta'] == x['base'] for x in parado)
    assert abs(sum(funil.PESOS_PLANO.values()) - 1) < 1e-9
    assert {c for c, _ in funil.CANAIS_TRAFEGO} == set(funil.PESOS_PLANO)


def test_marco_status_e_ritmo():
    ini = dt.date(2026, 11, 30)
    assert funil.marco_atual(ini, ini) == 30 and funil.marco_atual(ini, ini + dt.timedelta(days=31)) == 60
    assert funil.marco_atual(ini, ini + dt.timedelta(days=200)) == 90
    linhas = funil.meta_trafego({'busca': 400}, 700)
    st = funil.status_trafego(linhas, {'busca': 420}, ini, ini + dt.timedelta(days=3))
    assert st['marco'] == 30 and st['abaixo'] and st['real'] == 420 and st['meta'] == 500
    assert st['marco_em'] == dt.date(2026, 12, 30)
    assert funil.ritmo(True) == {'paginas_dia': 100, 'lote_semana': 300, 'toques_dia': 30, 'acelerado': True}
    assert funil.ritmo(False)['paginas_dia'] == 50 and 100 <= funil.ritmo(False)['lote_semana'] <= 300


def test_canais_e_estagios():
    assert funil.canal_do_toque({'ref': 'chatgpt.com'}) == 'ia'
    assert funil.canal_do_toque({'ref': 'www.google.com.br'}) == 'busca'
    assert funil.canal_do_toque({'us': 'outbound', 'um': 'outbound'}) == 'outbound'
    assert funil.canal_do_toque({'in': 1}) == 'indicacao'
    assert funil.canal_do_toque({}) == 'direto'
    assert funil.estagio_do_caminho('/comparar/econodata-vs-speedio') == 'T1'
    assert funil.estagio_do_caminho('/modelos/x') == 'T2'
    assert funil.estagio_do_caminho('/glossario/icp') == 'T3'
    assert funil.PAGINAS_ICP.search('/precos') and not funil.PAGINAS_ICP.search('/empresas/usinagem/caxias-do-sul-rs')
    pol = {'T1': True, 'T2': False, 'T3': False}
    assert funil.tipos_liberados(pol) == {'comparativo', 'setor', 'preco'}


def test_emails_de_ativacao():
    agora = dt.datetime(2026, 11, 30, 12)
    base = {'plano_expira': agora + dt.timedelta(days=8), 'criado_em': agora - dt.timedelta(days=3),
            'funil_ultimo_email_em': agora - dt.timedelta(days=3)}
    for col in ef.COLUNA.values():
        base[col] = False
    sem_leads = dict(base)
    assert ef._etapa_devida(sem_leads, {'validos': 0, 'contatados': 0}, agora) == 'semleads'
    recente = dict(base, criado_em=agora - dt.timedelta(hours=5))
    assert ef._etapa_devida(recente, {'validos': 0, 'contatados': 0}, agora) is None
    com_leads = dict(base, trial_email_leads_sent=True)
    assert ef._etapa_devida(com_leads, {'validos': 12, 'contatados': 0}, agora) == 'contato'
    assert ef._etapa_devida(com_leads, {'validos': 12, 'contatados': 2}, agora) is None
    cedo = dict(com_leads, funil_ultimo_email_em=agora - dt.timedelta(hours=30))
    assert ef._etapa_devida(cedo, {'validos': 12, 'contatados': 0}, agora) is None
    assunto, html = ef.MODELOS['contato']('Empresa X', {'validos': 12, 'cnpj': 3, 'decisor': 2, 'contatados': 0},
                                          agora + dt.timedelta(days=8), 'https://app', 97)
    assert '12' in assunto and '/dashboard' in html


def test_encaixe_do_lead_da_isca():
    alto = ativacao.encaixe_lead('ana@metalurgica.com.br', 'Metalúrgica X', 'diagnostico-prospeccao',
                                 {'dados': {'nota': 40}})
    baixo = ativacao.encaixe_lead('fulano@gmail.com', '', 'calculadora-cac', {'dados': {}})
    assert alto >= 70 > baixo


def test_mensagens_do_canal_direto_tem_saida_utm_e_nao_inventam():
    p = {'id': 9, 'empresa': 'Usinagem Alfa', 'segmento': 'usinagem', 'socio_nome': 'MARIA SOUZA'}
    msgs = cd.mensagens(p, 'Usinagem', 'Caxias do Sul', 'segredo')
    assert len(msgs['whatsapp']) == len(msgs['email']) == len(msgs['linkedin']) == 4
    token = cd.token_saida(9, 'segredo')
    assert cd.prospect_do_token(token, 'segredo') == 9 and cd.prospect_do_token(token, 'outro') is None
    for texto in msgs['whatsapp'] + [b for _, b in msgs['email']]:
        assert token in texto                                            # saída em 1 clique em toda mensagem
    assert 'utm_source=outbound' in msgs['email'][0][1] and 'Olá, Maria!' in msgs['email'][0][1]
    assert 'cadastro público do CNPJ' in msgs['email'][0][1]             # de onde veio o contato
    alto = cd.encaixe({'porte': '05', 'email': 'compras@alfa.com.br', 'socio_nome': 'X', 'telefone': '1', 'uf': 'RS'})
    baixo = cd.encaixe({'porte': '01', 'email': 'a@gmail.com', 'uf': 'AM'})
    assert alto > 80 > baixo


def test_envio_em_um_clique_e_assinatura(monkeypatch):
    texto = 'Olá! Aqui é [seu nome], do TurboVenda. Sair: https://x/descadastrar/p1.abc'
    wa = cd.link_whatsapp('(54) 99999-1234', texto)
    assert wa.startswith('https://wa.me/5554999991234?text=') and '%20' in wa
    assert cd.link_whatsapp('5430001234', 'oi').startswith('https://wa.me/555430001234')      # fixo com DDD
    assert cd.link_whatsapp('0800 123 4567', 'oi') is None and cd.link_whatsapp('', 'oi') is None
    em = cd.link_email('compras@alfa.com.br', 'Assunto & teste', texto)
    assert em.startswith('mailto:compras@alfa.com.br?subject=Assunto%20%26%20teste&body=')
    assert cd.link_email('sem-arroba', 'a', 'b') is None
    li = cd.link_linkedin({'socio_nome': 'MARIA SOUZA', 'empresa': 'Usinagem Alfa'})
    assert '/search/results/people/' in li and 'Maria%20Souza' in li
    monkeypatch.delenv('AUTOR_NOME', raising=False)
    assert '[seu nome]' in cd.assinar(texto)
    monkeypatch.setenv('AUTOR_NOME', 'Ana Lima')
    msgs = cd.mensagens({'id': 1, 'empresa': 'Alfa', 'segmento': 'usinagem'}, 'Usinagem', 'Caxias do Sul', 's')
    assert 'Aqui é Ana Lima' in msgs['whatsapp'][0] and '[seu nome]' not in msgs['email'][0][1]


def test_estagio_e_prioridade_do_mapa():
    assert mapa_buscas.estagio('alternativa ao econodata') == 'T1'
    assert mapa_buscas.estagio('software de prospecção para indústria') == 'T1'
    assert mapa_buscas.estagio('modelo de e-mail de prospecção') == 'T2'
    assert mapa_buscas.estagio('o que é icp') == 'T3'
    t1 = mapa_buscas.prioridade_v2('alternativa ao econodata', 'comercial', 'T1', 100, 8)
    t3 = mapa_buscas.prioridade_v2('o que é icp', 'informacional', 'T3', 100, 8)
    assert t1 > t3
