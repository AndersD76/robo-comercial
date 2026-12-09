# -*- coding: utf-8 -*-
"""Oferta de entrada, link de pagamento em 1 clique, garantia e prêmio da
indicação.

Em 01/12/2026: 85 testes, 68 vencidos em 30 dias e nenhuma tentativa de
pagamento desde o lançamento. O caminho do e-mail ao Pix passava por login,
painel e um modal que abria no Pro de R$ 297. Daqui saem:

  - 1º mês pela metade para quem nunca pagou (regra 6 do dono: até 50%);
  - link de pagamento assinado, sem login (/pagar/<token>);
  - garantia de 7 dias na 1ª compra, devolvida pelo próprio app;
  - indique e ganhe: 30 dias para quem indicou quando o indicado paga e
    passa da garantia.

Em 08/12/2026 (ciclo tv-pagamento-no-app) o link passou a vencer: vale 7 dias
a partir de quando foi gerado (e-mail enviado, tela aberta). Link vencido ou
do formato antigo, sem prazo, não abre o pagamento: leva a /assinar, que
pede o login e abre a tela de planos da própria conta.

Sem banco e sem Flask: as regras ficam testáveis isoladas.
"""
import hmac
import time
from datetime import timedelta

DESCONTO_1O_MES = 0.5
CODIGO_OFERTA = '1mes50'
GARANTIA_DIAS = 7
PREMIO_INDICACAO_DIAS = 30
VALIDADE_LINK_DIAS = 7
_TAM_ASSINATURA = 24


def preco(valor_base, primeira_compra):
    """Preço cobrado agora: metade no 1º mês de quem nunca pagou."""
    valor = float(valor_base)
    return round(valor * (1 - DESCONTO_1O_MES), 2) if primeira_compra else valor


def valor_minimo(valor_base, metadata, ja_pagou_antes):
    """Menor valor aceito para liberar o plano. O preço é sempre definido no
    servidor; isto é só a conferência na volta do Mercado Pago."""
    oferta = (metadata or {}).get('oferta') == CODIGO_OFERTA
    return preco(valor_base, oferta and not ja_pagou_antes) - 0.01


def reais(valor):
    """R$ 97 ou R$ 48,50."""
    valor = float(valor)
    if valor.is_integer():
        return f'R$ {valor:.0f}'
    return f'R$ {valor:.2f}'.replace('.', ',')


def _assinatura(segredo, uid, vence):
    # O propósito ("pagar") entra na assinatura: o mesmo segredo assina o
    # descadastro e a indicação, e um token de um não serve no outro
    return hmac.new(str(segredo).encode(), f'pagar:{int(uid)}:{int(vence)}'.encode(),
                    'sha256').hexdigest()[:_TAM_ASSINATURA]


def token_pagar(segredo, uid, agora=None, dias=VALIDADE_LINK_DIAS):
    """Token do link de pagamento: <id>.<vence em (unix)>.<HMAC>. Só abre o
    pagamento da própria conta, por `dias` dias: não mostra e-mail nem nome
    e não dá acesso ao painel (não cria sessão)."""
    vence = int((time.time() if agora is None else agora) + dias * 86400)
    return f'{int(uid)}.{vence}.{_assinatura(segredo, uid, vence)}'


def _partes(token):
    partes = str(token or '').split('.')
    if len(partes) != 3:
        return None
    uid, vence, assinatura = partes
    if not (uid.isascii() and uid.isdigit() and len(uid) <= 12
            and vence.isascii() and vence.isdigit() and len(vence) <= 11 and assinatura):
        return None
    return int(uid), int(vence), assinatura


def uid_do_token(segredo, token, agora=None):
    """Id da conta se o token é nosso, está inteiro e dentro do prazo; senão None."""
    p = _partes(token)
    if not p:
        return None
    uid, vence, assinatura = p
    if not hmac.compare_digest(assinatura.encode(), _assinatura(segredo, uid, vence).encode()):
        return None
    if vence < (time.time() if agora is None else agora):
        return None
    return uid


def garantia_ate(aplicado_em):
    return aplicado_em + timedelta(days=GARANTIA_DIAS) if aplicado_em else None


def pode_devolver(pagamento, agora, pagamentos_aplicados):
    """Garantia vale para a 1ª compra aprovada, até 7 dias depois de liberada."""
    if not pagamento or pagamento.get('status') != 'approved' or not pagamento.get('aplicado_em'):
        return False
    if pagamentos_aplicados != 1:
        return False
    return agora <= garantia_ate(pagamento['aplicado_em'])
