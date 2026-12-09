# -*- coding: utf-8 -*-
"""Teste grátis com cartão (experimento teste_cartao, ação tv-ab-cartao).

Pergunta do teste: pedir o cartão no cadastro (teste de 14 dias com cobrança
automática no fim) faz mais gente pagar do que o teste sem cartão de hoje?

Versão "com": logo depois do cadastro a pessoa cadastra o cartão numa
assinatura do Mercado Pago (preapproval) cuja 1ª cobrança só acontece no fim
dos 14 dias. O cartão é digitado na página do próprio Mercado Pago, nunca no
TurboVenda. Cancelar no painel antes do fim não cobra nada.

A alocação vem da variável EXP_TESTE_CARTAO_PCT (0 a 100: % dos visitantes
na versão "com"). O PADRÃO É 0: o experimento fica desligado, ninguém é
sorteado e nenhuma tela muda. Ligar é decisão do Daniel (cobrar cartão
automaticamente), depois de validar o fluxo no sandbox do Mercado Pago.

Aqui só a regra (sem banco, sem rede e sem Flask); app.py faz as chamadas.
"""
import datetime as dt
import re

VARIAVEL_PCT = 'EXP_TESTE_CARTAO_PCT'
VERSOES = ('sem', 'com')
PLANO = 'starter'
# Teste acabou com a assinatura autorizada: o Mercado Pago cobra no dia, mas
# o aviso pode chegar horas depois (e ele tenta de novo se o cartão recusar).
# Nesse intervalo a conta segue aberta em vez de cair na tela de planos.
CARENCIA_COBRANCA_DIAS = 3
STATUS_CONHECIDOS = ('pending', 'authorized', 'paused', 'cancelled')
_ID_ASSINATURA = re.compile(r'^[0-9A-Za-z]{8,64}$')
_REFERENCIA = re.compile(r'^user_(\d{1,12})_([a-z]{2,20})$')


def pct(valor):
    """% dos visitantes na versão "com" (0 a 100). Vazio ou inválido = 0."""
    try:
        n = int(str(valor).strip())
    except (TypeError, ValueError):
        return 0
    return min(max(n, 0), 100)


def versao(balde, pct_com):
    """Versão para o balde estável do visitante (0 a 99)."""
    return VERSOES[1] if int(balde) % 100 < pct_com else VERSOES[0]


def id_valido(valor):
    """Id de assinatura do Mercado Pago (alfanumérico)."""
    return bool(_ID_ASSINATURA.match(str(valor or '')))


def dono_da_referencia(ref):
    """(user_id, plano) de "user_<id>_<plano>", ou (None, None)."""
    m = _REFERENCIA.match(str(ref or ''))
    return (int(m.group(1)), m.group(2)) if m else (None, None)


def inicio_cobranca(fim_teste, agora):
    """1ª cobrança = fim do teste grátis; nunca no passado (o MP recusa)."""
    minimo = agora + dt.timedelta(hours=1)
    return fim_teste if fim_teste and fim_teste > minimo else minimo


def iso_utc(momento):
    """Data no formato que o Mercado Pago aceita, a partir de UTC sem fuso."""
    return momento.strftime('%Y-%m-%dT%H:%M:%S.000+00:00')


def corpo_assinatura(uid, email, plano, nome_plano, valor, inicio_utc, volta):
    """Pedido de assinatura sem plano associado, com pagamento pendente: o
    Mercado Pago devolve o init_point (página dele, onde a pessoa digita o
    cartão). A referência é a mesma do checkout (user_<id>_<plano>): é por
    ela que o Prospecta reconhece a venda."""
    return {
        'reason': nome_plano,
        'external_reference': f'user_{int(uid)}_{plano}',
        'payer_email': email,
        'auto_recurring': {
            'frequency': 1,
            'frequency_type': 'months',
            'start_date': iso_utc(inicio_utc),
            'transaction_amount': round(float(valor), 2),
            'currency_id': 'BRL',
        },
        'back_url': volta,
        'status': 'pending',
    }


def bloqueio(conta, agora):
    """Para onde a conta (linha de users) vai ao abrir uma página logada:
    'vencido' (tela de planos), 'cartao' (cadastrar o cartão) ou None.

    `plano_expira` e `agora` no mesmo referencial (UTC sem fuso)."""
    if not conta or (conta.get('plano') or 'trial') != 'trial':
        return None
    expira = conta.get('plano_expira')
    if expira and expira < agora:
        if (conta.get('mp_assinatura_status') == 'authorized'
                and expira > agora - dt.timedelta(days=CARENCIA_COBRANCA_DIAS)):
            return None   # aguardando a cobrança automática do fim do teste
        return 'vencido'
    if conta.get('teste_cartao') == VERSOES[1] and not conta.get('mp_assinatura_autorizada_em'):
        return 'cartao'
    return None


def valor_aceito(valor_pago, valor_combinado):
    """A cobrança da assinatura libera o plano se for pelo menos o valor
    combinado com o Mercado Pago (centavo de folga)."""
    try:
        return float(valor_pago) >= float(valor_combinado) - 0.01
    except (TypeError, ValueError):
        return False


def subscription_id(pagamento):
    """Id da assinatura que gerou este pagamento, se veio de uma."""
    poi = (pagamento or {}).get('point_of_interaction') or {}
    dados = poi.get('transaction_data') or {}
    sid = dados.get('subscription_id') or ((pagamento or {}).get('metadata') or {}).get('preapproval_id')
    return str(sid) if sid and id_valido(sid) else None
